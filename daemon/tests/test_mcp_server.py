"""`agentring mcp` as an agent sees it: a real subprocess over stdio against a real relay."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

import httpx
from typer.testing import CliRunner

from agentring.cli import app

from .conftest import API_KEY
from .test_e2e import simulate_phone_pairing


class Client:
    def __init__(self, env: dict[str, str]):
        self.p = subprocess.Popen([sys.executable, "-m", "agentring.cli", "mcp"], env=env, text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.next_id = 0

    def send(self, msg: dict) -> None:
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()

    def request(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}})
        line = self.p.stdout.readline()
        assert line, self.p.stderr.read()
        msg = json.loads(line)
        assert msg["id"] == self.next_id
        return msg

    def tool(self, name: str, **args) -> dict:
        return self.request("tools/call", {"name": name, "arguments": args})["result"]

    def close(self) -> None:
        self.p.stdin.close()
        assert self.p.wait(10) == 0


def test_mcp_server_messages(relay: str, agentring_home):
    r = CliRunner().invoke(app, ["init", "--relay", relay, "--api-key", API_KEY])
    assert r.exit_code == 0, r.output
    tok = json.loads(CliRunner().invoke(app, ["pair", "--no-wait", "--json"]).output)
    phone = simulate_phone_pairing(tok["qr_payload"])

    env = {**os.environ, "AGENTRING_HOME": str(agentring_home), "GEMINI_API_KEY": ""}
    c = Client(env)
    try:
        init = c.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "test", "version": "1"}})["result"]
        assert init["protocolVersion"] == "2025-06-18" and init["serverInfo"]["name"] == "agentring"
        c.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert c.request("ping")["result"] == {}
        names = [t["name"] for t in c.request("tools/list")["result"]["tools"]]
        assert names == ["send_message", "get_replies", "call", "status"]

        st = c.tool("status")
        assert not st["isError"] and st["structuredContent"]["phones"][0]["name"] == "Test Phone"

        sent = c.tool("send_message", text="¿Despliego?")
        msg_id = sent["structuredContent"]["msg_id"]
        assert json.loads(sent["content"][0]["text"]) == {"msg_id": msg_id}

        assert c.tool("get_replies")["structuredContent"] == {"replies": []}

        def phone_replies_later():
            time.sleep(1)
            httpx.post(f"{relay}/v1/messages", headers=phone["headers"], json={"text": "sí", "reply_to": msg_id})

        threading.Thread(target=phone_replies_later).start()
        t0 = time.time()
        got = c.tool("get_replies", wait_s=20)["structuredContent"]["replies"]
        assert [(m["text"], m["reply_to"]) for m in got] == [("sí", msg_id)]
        assert time.time() - t0 < 15
        assert c.tool("get_replies")["structuredContent"] == {"replies": []}  # each reply once

        call = c.tool("call", reason="test")
        assert call["isError"] and ("GEMINI_API_KEY" in call["content"][0]["text"]
                                    or "[voice]" in call["content"][0]["text"])
        assert c.tool("send_message")["isError"]  # missing text
        assert c.request("tools/call", {"name": "nope"})["error"]["code"] == -32602
        assert c.request("nope/method")["error"]["code"] == -32601
    finally:
        c.close()


def test_server_starts_without_configuration() -> None:
    """Not configured yet: the server still lists its tools (clients and directories inspect it
    first) and a tool call says what is missing instead of the process exiting."""
    import asyncio

    from agentring.mcp_server import NotConfiguredTools, handle_rpc

    tools = NotConfiguredTools("Run: agentring init")

    async def run() -> tuple[dict, dict]:
        listed = await handle_rpc(tools, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})  # type: ignore[arg-type]
        called = await handle_rpc(tools, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",  # type: ignore[arg-type]
                                          "params": {"name": "send_message", "arguments": {"text": "hi"}}})
        assert listed and called
        return listed, called

    listed, called = asyncio.run(run())
    assert {t["name"] for t in listed["result"]["tools"]} == {"send_message", "get_replies", "call", "status"}
    assert called["result"]["isError"] is True
    assert "not set up" in called["result"]["content"][0]["text"] and "agentring init" in called["result"]["content"][0]["text"]


def test_init_takes_the_key_from_stdin_or_the_environment(relay: str, agentring_home, monkeypatch):
    """`--api-key ak_...` stays in shell history and `ps`: `--api-key -` or AGENTRING_API_KEY don't."""
    from agentring.config import load_settings

    monkeypatch.delenv("AGENTRING_API_KEY", raising=False)
    r = CliRunner().invoke(app, ["init", "--relay", relay, "--api-key", "-"], input=f"{API_KEY}\n")
    assert r.exit_code == 0, r.output
    assert load_settings().api_key == API_KEY and API_KEY not in r.output
    (agentring_home / ".env").unlink()

    r = CliRunner().invoke(app, ["init", "--relay", relay], env={"AGENTRING_API_KEY": API_KEY})
    assert r.exit_code == 0, r.output
    assert load_settings().api_key == API_KEY

    r = CliRunner().invoke(app, ["init", "--relay", relay], input="")  # no key anywhere
    assert r.exit_code != 0
    r = CliRunner().invoke(app, ["init", "--relay", relay, "--api-key", "-"], input="not-a-key\n")
    assert r.exit_code != 0 and "ak_" in r.output


class _FakeRelay:
    """A relay with one event log; `write` is the user (or another agent) sending a message."""

    relay_url = "http://127.0.0.1:1"

    def __init__(self) -> None:
        self.log: list[dict] = []

    def write(self, sender: str, text: str, reply_to: str | None = None) -> dict:
        n = len(self.log) + 1
        ev = {"type": "msg.new", "seq": n, "msg_id": f"msg_{n:04}", "from": sender, "text": text, "ts": 1000 * n,
              **({"reply_to": reply_to} if reply_to else {})}
        self.log.append(ev)
        return {"msg_id": ev["msg_id"], "text": text, "created_at": ev["ts"]}

    def post_message(self, text: str, reply_to: str | None = None) -> dict:
        return self.write("agent", text, reply_to)

    def status(self) -> dict:
        return {"relay_id": "rly_1"}

    def list_events(self, after_seq: int) -> dict:
        return {"events": [e for e in self.log if e["seq"] > after_seq], "has_more": False}

    def mark_read(self, msg_id: str) -> None:
        pass

    def close(self) -> None:
        pass


def test_get_replies_says_which_answer_the_agents_last_message(tmp_path):
    import asyncio

    from agentring.mcp_server import NOT_AN_ANSWER, AgentringTools
    from agentring.store import Store

    relay = _FakeRelay()

    def tools(name: str) -> AgentringTools:
        return AgentringTools(relay, Store(tmp_path / f"{name}.db"), poll_s=0.01)  # type: ignore[arg-type]

    def read(t: AgentringTools) -> tuple[list, bool]:
        out = asyncio.run(t.get_replies())
        assert out.get("note") in (None, NOT_AN_ANSWER) and all(r["age_s"] > 0 for r in out["replies"])
        return [(r["text"], r["answers_last_message"]) for r in out["replies"]], "note" in out

    a = tools("a")
    asyncio.run(a.send_message("Restart staging?"))
    relay.write("user", "yes")
    assert read(a) == ([("yes", True)], False)

    # A late yes to an earlier question, then one to the last.
    asyncio.run(a.send_message("Restart staging again?"))
    relay.write("user", "ok")
    q = asyncio.run(a.send_message("Delete the production database?"))["msg_id"]
    assert read(a) == ([("ok", False)], True)
    relay.write("user", "no")
    assert read(a) == ([("no", True)], False)

    # Another agent wrote in between: the yes may be for it, unless it says what it answers.
    relay.write("agent", "Do you get my messages?")
    relay.write("user", "yes")
    relay.write("user", "never", reply_to=q)
    assert read(a) == ([("yes", False), ("never", True)], True)

    # A new installation gets what was written before it, but none of it answers its question.
    b = tools("b")
    asyncio.run(b.send_message("Delete the old backups?"))
    replies, noted = read(b)
    assert len(replies) == 5 and noted and not any(ok for _, ok in replies)

    # A yes read after the agent sent something else still says what it was for.
    q = asyncio.run(a.send_message("Deploy v2?"))["msg_id"]
    relay.write("user", "go ahead")
    asyncio.run(a.send_message("Meanwhile: the tests are green"))
    (late,) = asyncio.run(a.get_replies())["replies"]
    assert late["answers_msg_id"] == q and late["answers_last_message"] is False

    # Restarted before the answer came: it can't tell whose the last message was, but it says which.
    last = asyncio.run(b.send_message("Now?"))["msg_id"]
    relay.write("user", "sure")
    b.close()
    out = asyncio.run(tools("b").get_replies())
    assert out["note"] == NOT_AN_ANSWER
    assert [(r["answers_msg_id"], r["answers_last_message"]) for r in out["replies"]][-1] == (last, None)

    # Written before any agent sent anything: it answers nothing.
    relay = _FakeRelay()
    relay.write("user", "hi")
    c = AgentringTools(relay, Store(tmp_path / "c.db"), poll_s=0.01)  # type: ignore[arg-type]
    (hi,) = asyncio.run(c.get_replies())["replies"]
    assert hi["answers_msg_id"] is None and hi["answers_last_message"] is False


def test_sessions_of_one_user_keep_their_own_last_message(tmp_path):
    """The HTTP server: one store per user, and each request has its MCP session."""
    import asyncio

    from agentring.mcp_server import MAX_LAST_SENT, AgentringTools
    from agentring.store import Store

    relay = _FakeRelay()
    shared = AgentringTools(relay, Store(tmp_path / "s.db"), poll_s=0.01)  # type: ignore[arg-type]

    def of(session: str | None) -> AgentringTools:
        view = shared.with_client(relay)  # type: ignore[arg-type]
        view.session = session
        return view

    def read(session: str | None) -> list:
        return [(r["answers_msg_id"], r["answers_last_message"]) for r in asyncio.run(of(session).get_replies())["replies"]]

    asyncio.run(of("deployer").send_message("Deploy to production?"))
    mail = asyncio.run(of("mail").send_message("Do you get my messages?"))["msg_id"]
    relay.write("user", "yes")
    assert read("deployer") == [(mail, False)]
    relay.write("user", "yes")
    assert read("mail") == [(mail, True)]
    for session in (None, "deployer after a restart"):  # it can't tell who is asking: never "true"
        asyncio.run(of(session).get_replies())
        relay.write("user", "yes")
        assert read(session) == [(mail, None)]
    for i in range(MAX_LAST_SENT + 5):
        asyncio.run(of(f"s{i}").send_message("hi"))
    assert len(shared._last_sent) == MAX_LAST_SENT
