"""agentring cloud end to end: a real relay in hub mode, `agentring mcp-http` resolving
tenant keys through the hub's admin API, the daemon's RelayClient against a tenant URL."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from agentring.mcp_server import AgentringTools
from agentring.relay_client import RelayClient, RelayError

from .conftest import HUB_ADMIN_TOKEN
from .test_e2e import simulate_phone_pairing
from agentring import mcp_http

from .test_mcp_http import Client, post_raw, start, until, wait_replies  # noqa: F401 (fixture)

ADMIN = {"authorization": f"Bearer {HUB_ADMIN_TOKEN}"}


def new_tenant(hub: str, **limits) -> dict:
    r = httpx.post(f"{hub}/admin/v1/tenants", headers=ADMIN, json={"agent_name": "Cloud", "limits": limits})
    assert r.status_code == 201, r.text
    return r.json()


def test_mcp_http_against_a_hub(hub: str, start):
    a, b = new_tenant(hub), new_tenant(hub, messages_per_day=1)
    base_a = a["tenant"]["base_url"]
    assert base_a == f"{hub}/t/{a['tenant']['tenant_id']}"

    # The daemon's client works unchanged against a tenant base URL.
    with RelayClient(base_a, a["api_key"]) as rc:
        assert rc.status()["agent_name"] == "Cloud"
        phone = simulate_phone_pairing(rc.create_pairing_token()["qr_payload"])
    with RelayClient(base_a, b["api_key"]) as wrong:
        try:
            wrong.status()
            raise AssertionError("another tenant's key must not work")
        except RelayError as e:
            assert e.status == 401

    s = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN, poll_s=0.3, upgrade_url="https://cloud.example/app#usage")
    ca = Client(s.url, a["api_key"])
    ca.initialize()
    st = ca.tool("status")["structuredContent"]
    assert [p["name"] for p in st["phones"]] == ["Test Phone"]

    sent = ca.tool("send_message", text="hello from the cloud")["structuredContent"]
    httpx.post(f"{base_a}/v1/messages", headers=phone["headers"], json={"text": "got it", "reply_to": sent["msg_id"]})
    replies = ca.tool("get_replies", wait_s=10)["structuredContent"]["replies"]
    assert [m["text"] for m in replies] == ["got it"]

    # Tenant B: its own (empty) phone list, and its plan's message limit shows as a tool error.
    cb = Client(s.url, b["api_key"])
    cb.initialize()
    assert cb.tool("status")["structuredContent"]["phones"] == []
    assert not cb.tool("send_message", text="one")["isError"]
    over = cb.tool("send_message", text="two")
    assert over["isError"] and "quota_exceeded" in over["content"][0]["text"]
    assert "upgrade to Pro at https://cloud.example/app#usage" in over["content"][0]["text"]

    # Unknown and disabled accounts get 401 from the MCP server.
    assert Client(s.url, "ak_unknown").post({"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401
    tid_b = b["tenant"]["tenant_id"]
    assert httpx.patch(f"{hub}/admin/v1/tenants/{tid_b}", headers=ADMIN, json={"disabled": True}).status_code == 200
    s2 = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN)  # fresh key cache
    assert Client(s2.url, b["api_key"]).post({"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401


def test_rotated_key_never_borrows_the_new_one(hub: str, start):
    a = new_tenant(hub)
    tid, old = a["tenant"]["tenant_id"], a["api_key"]
    s = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN, poll_s=0.3)
    c_old = Client(s.url, old)
    c_old.initialize()
    assert not c_old.tool("status")["isError"]  # the old key is now cached as valid

    new = httpx.post(f"{hub}/admin/v1/tenants/{tid}/api-key", headers=ADMIN).json()["api_key"]
    c_new = Client(s.url, new)
    c_new.initialize()
    assert not c_new.tool("send_message", text="with the new key")["isError"]
    # The old key must not ride on the new key's client: the relay refuses it...
    refused = c_old.tool("send_message", text="with the old key")
    assert refused["isError"] and "401" in refused["content"][0]["text"]
    # ...and from then on the MCP server refuses it too, while the new key keeps working.
    assert c_old.post({"jsonrpc": "2.0", "id": 99, "method": "ping"}).status_code == 401
    assert not c_new.tool("status")["isError"]
    msgs = httpx.get(f"{a['tenant']['base_url']}/v1/messages", headers={"authorization": f"Bearer {new}"}).json()
    assert [m["text"] for m in msgs["messages"]] == ["with the new key"]


def test_a_deleted_account_is_refused_at_once(hub: str, start):
    a = new_tenant(hub)
    s = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN)
    c = Client(s.url, a["api_key"])
    c.initialize()
    assert not c.tool("status")["isError"]  # cached as valid
    assert httpx.delete(f"{hub}/admin/v1/tenants/{a['tenant']['tenant_id']}", headers=ADMIN).status_code == 204
    assert c.tool("status")["isError"]  # the relay says the tenant is gone...
    assert c.post({"jsonrpc": "2.0", "id": 99, "method": "ping"}).status_code == 401  # ...so the key is dropped


def test_a_new_session_rechecks_the_key(hub: str, start):
    a = new_tenant(hub)
    s = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN)
    c = Client(s.url, a["api_key"])
    c.initialize()  # the key is now cached as valid
    assert httpx.delete(f"{hub}/admin/v1/tenants/{a['tenant']['tenant_id']}", headers=ADMIN).status_code == 204
    r = Client(s.url, a["api_key"]).post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                          "params": {"protocolVersion": "2025-06-18", "capabilities": {}}})
    assert r.status_code == 401


def test_an_agent_token_works_like_the_key(hub: str, start):
    a = new_tenant(hub)
    tid, base = a["tenant"]["tenant_id"], a["tenant"]["base_url"]
    with RelayClient(base, a["api_key"]) as rc:
        simulate_phone_pairing(rc.create_pairing_token()["qr_payload"])
    tok = httpx.post(f"{hub}/admin/v1/tenants/{tid}/agent-tokens", headers=ADMIN, json={"ttl_s": 60}).json()
    s = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN, poll_s=0.3)
    c = Client(s.url, tok["agent_token"])  # stateless: no initialize
    assert [p["name"] for p in c.tool("status")["structuredContent"]["phones"]] == ["Test Phone"]
    assert not c.tool("send_message", text="test message")["isError"]
    # Rotating the key revokes the token.
    httpx.post(f"{hub}/admin/v1/tenants/{tid}/api-key", headers=ADMIN)
    assert c.tool("status")["isError"]
    assert c.post({"jsonrpc": "2.0", "id": 99, "method": "ping"}).status_code == 401


def agent_token(hub: str, tid: str, ttl_s: int = 600) -> str:
    r = httpx.post(f"{hub}/admin/v1/tenants/{tid}/agent-tokens", headers=ADMIN, json={"ttl_s": ttl_s})
    assert r.status_code == 201, r.text
    return r.json()["agent_token"]


def resolves(hub: str, key: str) -> bool:
    return httpx.post(f"{hub}/admin/v1/resolve-key", headers=ADMIN, json={"api_key": key}).status_code == 200


def test_an_agent_token_works_for_every_tool(hub: str, start, monkeypatch):
    """What an OAuth client (ChatGPT) gets: an at_ token. A call runs with a token of its own."""
    a = new_tenant(hub)
    tid, base = a["tenant"]["tenant_id"], a["tenant"]["base_url"]
    with RelayClient(base, a["api_key"]) as rc:
        phone = simulate_phone_pairing(rc.create_pairing_token()["qr_payload"])
    tok = agent_token(hub, tid)
    seen: list[str] = []

    async def fake_call(self, reason, context=None, urgent=False):
        # The voice AI's relay work, with the client the server gives a placed call.
        client = await self.client_for_call()
        seen.append(client._http.headers["authorization"].removeprefix("Bearer "))
        # (No LiveKit in this hub, so no real call: the relay requests a call's voice AI makes
        # with that client after it, like the missed-call message, are what matters here.)
        relay_id = (await asyncio.to_thread(client.status))["relay_id"]
        await asyncio.to_thread(client.post_message, "missed you")
        return {"relay_id": relay_id}

    monkeypatch.setattr(AgentringTools, "call", fake_call)
    s = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN, poll_s=0.3, sweep_s=0)
    c = Client(s.url, tok)
    c.initialize()
    assert [p["name"] for p in c.tool("status")["structuredContent"]["phones"]] == ["Test Phone"]
    sent = c.tool("send_message", text="from ChatGPT")["structuredContent"]
    httpx.post(f"{base}/v1/messages", headers=phone["headers"], json={"text": "ok", "reply_to": sent["msg_id"]})
    assert [m["text"] for m in c.tool("get_replies", wait_s=5)["structuredContent"]["replies"]] == ["ok"]

    res = c.tool("call", reason="Deploy needs your OK")
    assert not res["isError"], res
    assert res["structuredContent"]["relay_id"].startswith("rly_")
    # The call ran with a fresh token minted by the server, not the client's (which may expire mid-call).
    assert len(seen) == 1 and seen[0].startswith("at_") and seen[0] != tok
    assert resolves(hub, seen[0])
    # That token is dropped after the call: not kept as one of the tenant's clients.
    assert until(lambda: s.server.pool._open[tid].clients.keys() == {mcp_http.key_hash(tok)})
    msgs = httpx.get(f"{base}/v1/messages", headers={"authorization": f"Bearer {tok}"}).json()["messages"]
    assert [m["text"] for m in msgs if m["from"] == "agent"] == ["from ChatGPT", "missed you"]

    # An API key is never swapped for a minted token.
    seen.clear()
    assert not Client(s.url, a["api_key"]).tool("call", reason="again")["isError"]
    assert seen == [a["api_key"]]


def test_a_call_goes_on_with_the_clients_token_if_the_hub_cannot_mint(hub: str, start, monkeypatch):
    a = new_tenant(hub)
    tok = agent_token(hub, a["tenant"]["tenant_id"])
    seen: list[str] = []

    async def fake_call(self, reason, context=None, urgent=False):
        client = await self.client_for_call()
        seen.append(client._http.headers["authorization"].removeprefix("Bearer "))
        return {"ok": True}

    async def no_token(self, tenant_id, ttl_s=3600):
        return None

    monkeypatch.setattr(AgentringTools, "call", fake_call)
    monkeypatch.setattr(mcp_http.KeyResolver, "mint_agent_token", no_token)
    s = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN, sweep_s=0)
    assert not Client(s.url, tok).tool("call", reason="x")["isError"]
    assert seen == [tok]


def test_a_call_token_is_minted_only_for_a_call_being_placed(hub: str, start, monkeypatch):
    """Bad or refused `call` requests mint nothing: only a call that gets as far as the relay
    placing it does, once."""
    a = new_tenant(hub)
    tok = agent_token(hub, a["tenant"]["tenant_id"])
    minted: list[str] = []
    real_mint = mcp_http.KeyResolver.mint_agent_token

    async def counting_mint(self, tenant_id, ttl_s=3600):
        minted.append(tenant_id)
        return await real_mint(self, tenant_id, ttl_s)

    pytest.importorskip("livekit")
    monkeypatch.setenv("AGENTRING_VOICE_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key-never-used")
    monkeypatch.setattr(mcp_http.KeyResolver, "mint_agent_token", counting_mint)
    busy = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN, sweep_s=0, max_calls=0)
    c = Client(busy.url, tok)
    for args in ({}, {"reason": ""}, {"reason": "x", "context": "y" * 9000}, {"reason": "x", "urgent": "yes"},
                 {"reason": "x", "caller_name": "\n"}, {"reason": "x", "voice": 7}):
        assert c.tool("call", **args)["isError"], args
    res = c.tool("call", reason="no slot")  # max_calls=0: busy before anything is placed
    assert res["isError"] and res["content"][0]["text"].startswith("busy")
    # A slot, but the relay refuses the call (here: no LiveKit): still nothing minted.
    res = Client(start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN, sweep_s=0).url, tok).tool("call", reason="x")
    assert res["isError"] and "(HTTP " in res["content"][0]["text"], res
    assert minted == []


def test_a_revoked_agent_token_cannot_place_a_call_from_the_cache(hub: str, start, monkeypatch):
    """The token is checked again, without the cache, before a call gets a token of its own."""
    a = new_tenant(hub)
    tid = a["tenant"]["tenant_id"]
    tok = agent_token(hub, tid)
    minted: list[str] = []

    async def fake_call(self, reason, context=None, urgent=False):
        await self.client_for_call()
        return {"ok": True}

    async def counting_mint(self, tenant_id, ttl_s=3600):
        minted.append(tenant_id)
        return None

    monkeypatch.setattr(AgentringTools, "call", fake_call)
    monkeypatch.setattr(mcp_http.KeyResolver, "mint_agent_token", counting_mint)
    s = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN, sweep_s=0)
    c = Client(s.url, tok)
    assert not c.tool("status")["isError"]  # the token is now cached as valid
    httpx.post(f"{hub}/admin/v1/tenants/{tid}/api-key", headers=ADMIN)  # revokes it
    res = c.tool("call", reason="x")
    assert res["isError"] and "no longer valid" in res["content"][0]["text"]
    assert minted == []


def test_with_oauth_a_refused_agent_token_is_an_http_401(hub: str, start):
    """Relay restarts and key rotations drop at_ tokens. The server may still have the token
    cached as valid; with OAuth on, the client gets a 401 (and refreshes), not tool errors."""
    meta = "https://cloud.example/.well-known/oauth-protected-resource/mcp"
    a = new_tenant(hub)
    tid = a["tenant"]["tenant_id"]
    s = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN, sweep_s=0, oauth_resource_metadata=meta)
    tok = agent_token(hub, tid)
    c = Client(s.url, tok)
    c.initialize()
    assert not c.tool("status")["isError"]  # cached as valid
    httpx.post(f"{hub}/admin/v1/tenants/{tid}/api-key", headers=ADMIN)  # revokes the token
    c.n += 1
    r = c.post({"jsonrpc": "2.0", "id": c.n, "method": "tools/call", "params": {"name": "status", "arguments": {}}})
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == f'Bearer realm="agentring", resource_metadata="{meta}", error="invalid_token"'
    # A new token for the same account (what a refresh gives) picks up the same session.
    c2 = Client(s.url, agent_token(hub, tid))
    c2.sid = c.sid
    assert not c2.tool("status")["isError"]


def test_a_deleted_tenants_mirror_goes_with_it(hub: str, start, tmp_path):
    """The hub says so on the next request of a key the server still has cached."""
    a, b = new_tenant(hub), new_tenant(hub)
    tid_a, tid_b = a["tenant"]["tenant_id"], b["tenant"]["tenant_id"]
    s = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN, sweep_s=0)
    ca, cb = Client(s.url, a["api_key"]), Client(s.url, b["api_key"])
    ca.initialize()
    cb.initialize()
    assert not ca.tool("status")["isError"] and not cb.tool("status")["isError"]
    tenants = tmp_path / "mcp-data" / "tenants"
    mirror_a, mirror_b = tenants / f"{tid_a}.db", tenants / f"{tid_b}.db"
    assert mirror_a.exists() and mirror_b.exists()

    assert httpx.delete(f"{hub}/admin/v1/tenants/{tid_a}", headers=ADMIN).status_code == 204
    assert ca.tool("status")["isError"]
    assert until(lambda: not list(tenants.glob(f"{tid_a}*")))
    assert mirror_b.exists()
    assert not cb.tool("status")["isError"]


def test_the_sweep_removes_mirrors_no_request_asks_about(hub: str, start, tmp_path):
    a, b = new_tenant(hub), new_tenant(hub)
    tid_a, tid_b = a["tenant"]["tenant_id"], b["tenant"]["tenant_id"]
    s = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN, sweep_s=0.2)
    ca, cb = Client(s.url, a["api_key"]), Client(s.url, b["api_key"])
    assert not ca.tool("status")["isError"] and not cb.tool("status")["isError"]
    tenants = tmp_path / "mcp-data" / "tenants"
    time.sleep(0.6)  # sweeps of live tenants change nothing, disabled ones included
    assert httpx.patch(f"{hub}/admin/v1/tenants/{tid_b}", headers=ADMIN, json={"disabled": True}).status_code == 200
    time.sleep(0.4)
    assert (tenants / f"{tid_a}.db").exists() and (tenants / f"{tid_b}.db").exists()

    assert httpx.delete(f"{hub}/admin/v1/tenants/{tid_a}", headers=ADMIN).status_code == 204
    assert until(lambda: not list(tenants.glob(f"{tid_a}*")))
    assert (tenants / f"{tid_b}.db").exists()


def test_a_tenant_at_its_cap_does_not_slow_the_others(hub: str, start):
    a, b = new_tenant(hub), new_tenant(hub)
    s = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN, max_inflight=2, poll_s=0.1, sweep_s=0)
    waiting = [post_raw(s.url, wait_replies(i), key=a["api_key"]) for i in (1, 2)]
    assert until(lambda: s.server.inflight.get(a["tenant"]["tenant_id"]) == 2)
    assert Client(s.url, a["api_key"]).post(wait_replies(3, 0)).status_code == 429

    cb = Client(s.url, b["api_key"])
    t0 = time.time()
    assert not cb.tool("status")["isError"]
    assert time.time() - t0 < 2
    for w in waiting:
        w.close()
    assert until(lambda: not s.server.inflight)  # a hang-up stops A's waits


def test_the_last_call_slot_is_kept_for_priority_tenants(hub: str, start, monkeypatch):
    """A hub tenant's `priority` (set by the control plane for paid plans) lets it take the
    slot(s) others can't: free accounts can't hold every line."""
    pytest.importorskip("livekit")
    monkeypatch.setenv("AGENTRING_VOICE_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key-never-used")
    free, paid = new_tenant(hub), new_tenant(hub)
    pid = paid["tenant"]["tenant_id"]
    assert httpx.patch(f"{hub}/admin/v1/tenants/{pid}", headers=ADMIN, json={"priority": True}).status_code == 200
    s = start(admin_url=hub, admin_token=HUB_ADMIN_TOKEN, sweep_s=0, max_calls=2)
    assert s.server.call_slots.reserved == 1
    assert asyncio.run(mcp_http.KeyResolver(s.cfg).tenant_priority(free["tenant"]["tenant_id"])) is False
    assert asyncio.run(mcp_http.KeyResolver(s.cfg).tenant_priority(pid)) is True

    s.server.call_slots.used = 1  # one call on: what is left is the kept slot
    res = Client(s.url, free["api_key"]).tool("call", reason="x")
    assert res["isError"] and res["content"][0]["text"].startswith("busy")
    res = Client(s.url, paid["api_key"]).tool("call", reason="x")  # gets the slot; this hub has no LiveKit
    assert res["isError"] and "calls_unavailable" in res["content"][0]["text"], res
    assert s.server.call_slots.used == 1  # given back
