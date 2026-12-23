"""agentring command-line interface."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import signal
import sys
import time
from datetime import datetime, timezone
from typing import Annotated, Any, Optional

import segno
import typer

from . import __version__
from .config import ConfigError, Settings, home_dir, load_settings, write_settings
from .relay_client import InsecureRelayError, RelayClient, RelayError
from .store import Store
from .sync import FatalSyncError, catch_up, run_ws

app = typer.Typer(
    help="Let your AI agent call and message your phone.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)
devices_app = typer.Typer(help="List or revoke paired phones.", no_args_is_help=False)
app.add_typer(devices_app, name="devices")
agents_app = typer.Typer(help="Your agents the voice AI can consult (agents.yaml).", no_args_is_help=False)
app.add_typer(agents_app, name="agents")
voice_app = typer.Typer(help="Voice AI tools.", no_args_is_help=True)
app.add_typer(voice_app, name="voice")

JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable JSON output.")]
AiOpt = Annotated[bool, typer.Option("--ai", help="A voice AI talks on the call (default Gemini Live; see --provider).")]
ProviderOpt = Annotated[
    Optional[str],
    typer.Option("--provider", help="--ai: voice provider: gemini, openai, grok, phonic, openrouter or local (default "
                 "AGENTRING_VOICE_PROVIDER, else gemini). Each needs its key: GEMINI_API_KEY, OPENAI_API_KEY, "
                 "XAI_API_KEY, PHONIC_API_KEY, OPENROUTER_API_KEY; local needs a server at AGENTRING_VOICE_URL "
                 "(docs/voice.md)."),
]
InstructionsOpt = Annotated[
    Optional[str], typer.Option("--instructions", help="--ai: system prompt, or @file to read it from a file.")
]
McpOpt = Annotated[Optional[list[str]], typer.Option("--mcp", help="--ai: MCP server URL whose tools the AI may use (repeatable).")]
ToolsOpt = Annotated[Optional[str], typer.Option("--tools", help="--ai: comma-separated allowlist of MCP tools.")]
ModelOpt = Annotated[Optional[str], typer.Option("--model", help="--ai: the provider's model (default AGENTRING_VOICE_MODEL, "
                                                 "else e.g. gemini-3.8-live, gpt-realtime-2.1).")]
AgentsFileOpt = Annotated[
    Optional[str],
    typer.Option("--agents", help="--ai: agents.yaml with your agents and MCP servers (default ~/.agentring/agents.yaml "
                 "if it exists; 'none' to skip it)."),
]


def _agents_config(path: str | None, *, required: bool = False) -> Any:
    from .voice.agents import AgentsConfigError, load_agents

    if path == "none":
        return None
    file = path or str(home_dir() / "agents.yaml")
    if path is None and not (home_dir() / "agents.yaml").exists():
        if required:
            raise _fail(f"no agents configured: create {file} (see docs/agents.md)")
        return None
    try:
        return load_agents(file)
    except AgentsConfigError as e:
        raise _fail(str(e)) from None


async def _build_ai(instructions: str | None, mcp: list[str] | None, tools: str | None, model: str | None,
                    voice: str | None, agents_file: str | None = None, provider: str | None = None) -> Any:
    try:
        from .voice.quick import build_agent
    except ImportError:
        raise _fail("voice support is not installed: install agentring with the [voice] extra") from None
    from .voice.providers import VoiceConfigError, resolve_voice

    try:
        choice = resolve_voice(provider, model, voice)
    except VoiceConfigError as e:
        raise _fail(f"--ai: {e}") from None
    logging.getLogger("agentring").info("voice AI: %s (%s)", choice.provider.label, choice.model)
    allow = [t.strip() for t in tools.split(",") if t.strip()] if tools else None
    agents = _agents_config(agents_file)
    try:
        return await build_agent(choice, instructions=instructions, mcp=mcp, allow=allow, agents=agents)
    except OSError as e:
        raise _fail(f"cannot read the instructions: {e}") from None


def _print_result(r: Any) -> None:
    for role, text in r.transcript:
        typer.echo(f"  {'you' if role == 'user' else 'agent'}: {text}")
    for t in r.tools:
        typer.echo(f"  [tool] {t['name']} {json.dumps(t['args'], ensure_ascii=False)} → {t['output'][:120]}")
    typer.echo(f"Call {r.end_reason}, {r.duration_s} s" if r.answered else f"Call {r.end_reason}")
    if r.fallback_msg_id:
        typer.echo(f"Sent the reason as a message instead ({r.fallback_msg_id})")


def _signals(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass


def _now_ms() -> int:
    return int(time.time() * 1000)


def _fail(msg: str, code: int = 1) -> typer.Exit:
    typer.secho(f"error: {msg}", fg=typer.colors.RED, err=True)
    return typer.Exit(code)


def _settings() -> Settings:
    try:
        return load_settings()
    except ConfigError as e:
        raise _fail(str(e)) from None


def _client(s: Settings) -> RelayClient:
    return RelayClient(s.relay_url, s.api_key)


def _emit_json(obj: Any) -> None:
    typer.echo(json.dumps(obj, ensure_ascii=False, indent=2))


def _fmt_ts(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")


_DURATION = re.compile(r"^(\d+)\s*([smhd])$")


def parse_since(value: str, now_ms: int | None = None) -> int:
    """Accepts a relative duration (30s, 10m, 2h, 1d), epoch milliseconds, or an ISO-8601 datetime."""
    now_ms = now_ms if now_ms is not None else _now_ms()
    v = value.strip()
    m = _DURATION.match(v)
    if m:
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
        return now_ms - int(m.group(1)) * mult * 1000
    if v.isdigit():
        return int(v)
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        raise typer.BadParameter("use e.g. 10m, 2h, 1d, epoch ms, or 2026-10-23T10:00:00") from None
    if dt.tzinfo is None:
        dt = dt.astimezone()  # local time
    return int(dt.timestamp() * 1000)


@app.callback()
def _root(
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # At DEBUG websockets logs every handshake header, API keys included.
    logging.getLogger("websockets").setLevel(logging.INFO)


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


@app.command()
def init(
    relay: Annotated[str, typer.Option("--relay", help="Relay base URL, e.g. https://relay.example.com")],
    api_key: Annotated[Optional[str], typer.Option("--api-key", help="Relay API key (ak_...); '-' reads it from "
                                                   "stdin. Default: AGENTRING_API_KEY, else asked for (hidden). "
                                                   "A key on the command line stays in shell history and `ps`.")] = None,
) -> None:
    """Configure the relay URL and API key (stored in ~/.agentring)."""
    import os

    if not relay.startswith(("https://", "http://")):
        raise _fail("--relay must be an http(s) URL")
    if api_key == "-":
        api_key = sys.stdin.readline().strip()
    elif api_key is None:
        api_key = os.environ.get("AGENTRING_API_KEY") or None
        if api_key is None and sys.stdin.isatty():
            api_key = typer.prompt("Relay API key (ak_...)", hide_input=True).strip()
        if not api_key:
            raise _fail("give the API key: `--api-key -` (stdin), AGENTRING_API_KEY, or --api-key ak_...")
    if not api_key.startswith("ak_"):
        raise _fail("the API key must start with ak_")
    try:
        with RelayClient(relay, api_key) as c:
            st = c.status()
    except (RelayError, InsecureRelayError) as e:
        raise _fail(str(e)) from None
    if not isinstance(st, dict) or not st.get("relay_id"):
        raise _fail(f"{relay} did not answer like an agentring relay; nothing was saved")
    home = write_settings(relay, api_key)
    typer.echo(f"Connected to relay {st['relay_id']} (agent name: {st.get('agent_name')}). Config saved in {home}")


@app.command()
def pair(
    wait: Annotated[bool, typer.Option("--wait/--no-wait", help="Wait until the phone pairs.")] = True,
    json_out: JsonOpt = False,
) -> None:
    """Show a QR code to pair the Android app (single use, valid 10 minutes)."""
    s = _settings()
    with _client(s) as c:
        try:
            known = {d["device_id"] for d in c.list_devices()}
            tok = c.create_pairing_token()
        except RelayError as e:
            raise _fail(str(e)) from None

        if json_out:
            _emit_json(tok)
        else:
            qr = segno.make(tok["qr_payload"], error="m")
            qr.terminal(compact=True, border=2)
            typer.echo("\nScan this QR code with the agentring app (Pair → Scan QR).")
            typer.echo("No camera? Copy this pairing code into the app (Pair → Paste code):\n")
            typer.echo(f"  {tok['qr_payload']}\n")
            typer.echo(f"Valid until {_fmt_ts(tok['expires_at'])}, single use.")
        if not wait:
            return

        if not json_out:
            typer.echo("Waiting for the phone… (Ctrl+C to stop)")
        try:
            while _now_ms() < tok["expires_at"]:
                time.sleep(2)
                new = [d for d in c.list_devices() if d["device_id"] not in known]
                if new:
                    d = new[0]
                    if json_out:
                        _emit_json({"paired": True, "device": d})
                    else:
                        typer.secho(f"Paired with {d['name']} ({d['device_id']}) ✓", fg=typer.colors.GREEN)
                    return
        except KeyboardInterrupt:
            raise typer.Exit(130) from None
        except RelayError as e:
            raise _fail(str(e)) from None
        raise _fail("pairing token expired; run `agentring pair` again")


_TERMINAL = {"ended", "missed", "declined", "canceled"}


@app.command()
def call(
    reason: Annotated[str, typer.Argument(help="Why you're calling; shown on the phone (max 500 chars).")],
    urgent: Annotated[bool, typer.Option("--urgent", help="Ring like an alarm, bypassing Do Not Disturb if allowed.")] = False,
    agent_name: Annotated[Optional[str], typer.Option("--agent-name", help="Caller name shown for this call.")] = None,
    greeting: Annotated[
        Optional[str], typer.Option("--greeting", help="What the agent says when the user answers (default: the reason).")
    ] = None,
    voice: Annotated[
        Optional[str], typer.Option("--voice", help="With --ai the model's voice (e.g. Charon, marin); otherwise the macOS `say` voice.")
    ] = None,
    ai: AiOpt = False,
    provider: ProviderOpt = None,
    instructions: InstructionsOpt = None,
    mcp: McpOpt = None,
    tools: ToolsOpt = None,
    model: ModelOpt = None,
    agents_file: AgentsFileOpt = None,
    fallback: Annotated[bool, typer.Option("--fallback/--no-fallback",
                                           help="--ai: if nobody answers, send the reason as a message.")] = True,
    json_out: JsonOpt = False,
) -> None:
    """Call the phone. Rings until answered (30 s). With --ai a voice AI talks to you; otherwise the agent greets and echoes you (audio test)."""
    if ai:
        return _ai_call(reason, urgent, agent_name, instructions, mcp, tools, model, voice, agents_file, fallback,
                        json_out, provider)
    try:
        from .voice.echo import EchoWorker, synthesize
    except ImportError:
        raise _fail("voice support is not installed: install agentring with the [voice] extra") from None

    s = _settings()
    log = logging.getLogger("agentring")
    client = _client(s)

    async def run() -> dict:
        after = (await asyncio.to_thread(client.list_events, 0, 1))["last_seq"]
        try:
            created = await asyncio.to_thread(
                client.create_call, reason, priority="urgent" if urgent else "normal", agent_name=agent_name
            )
        except RelayError as e:
            raise _fail(str(e)) from None
        c, join = created["call"], created["join"]
        t0 = c["created_at"]
        call_id = c["call_id"]
        if not json_out:
            typer.echo(f"Calling… {call_id} (Ctrl+C to hang up)")

        text = greeting if greeting is not None else f"{c['agent_name']}. {reason}"
        pcm = await asyncio.to_thread(synthesize, text, voice)
        user_left = asyncio.Event()
        worker = EchoWorker(pcm, user_left)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                pass

        def say(line: str) -> None:
            if not json_out:
                typer.echo(f"  +{(_now_ms() - t0) / 1000:5.1f}s  {line}")

        # Join the room while the phone rings; the user shouldn't wait for us after answering.
        joining = asyncio.create_task(worker.start(join["livekit_url"], join["livekit_token"]))
        joined = False
        try:
            state = c["state"]
            while state not in _TERMINAL:
                if joining.done() and not joined:
                    joined = True
                    if joining.exception():
                        log.error("could not join the call's room: %s", joining.exception())
                        typer.secho("error: the agent could not join the call (LiveKit unreachable?)", fg=typer.colors.RED, err=True)
                        stop.set()
                    else:
                        say("agent in the room")
                if user_left.is_set() and not stop.is_set():
                    # The room emptied. In a group call another phone may still answer
                    # while it rings: the relay decides when the call is over.
                    user_left.clear()
                    c = await asyncio.to_thread(client.get_call, call_id)
                    if c["state"] == "active":
                        say("everyone left; waiting while the other phones still ring")
                    state = c["state"]
                    continue
                if stop.is_set():
                    c = await asyncio.to_thread(client.end_call, call_id)
                    state = c["state"]
                    break
                page = await asyncio.to_thread(client.list_events, after, 100)
                for e in page["events"]:
                    after = e.get("seq", after)
                    if e.get("call_id") != call_id:
                        continue
                    t = e["type"]
                    if t == "call.ringing":
                        say(f"ringing on {e['device_id']}")
                    elif t == "call.accept":
                        # Group calls: later phones join while the call is active.
                        verb = "joined" if state == "active" else "answered"
                        say(f"{verb} on {e.get('device_id', 'the phone')}")
                        state = "active"
                    elif t == "call.decline":
                        # Group calls: one phone declining doesn't end the call.
                        say(f"declined on {e.get('device_id', 'the phone')}")
                        state = (await asyncio.to_thread(client.get_call, call_id))["state"]
                    elif t == "call.missed":
                        say("no answer")
                        state = "missed"
                    elif t == "call.end":
                        say(f"ended by {e['by']} ({e['reason']})")
                        state = "ended"
                try:
                    await asyncio.wait_for(asyncio.shield(stop.wait()), 0.3)
                except asyncio.TimeoutError:
                    pass
        finally:
            if not joining.done():
                joining.cancel()
            await asyncio.gather(joining, return_exceptions=True)
            await worker.stop()
        return await asyncio.to_thread(client.get_call, call_id)

    try:
        final = asyncio.run(run())
    finally:
        client.close()
    if json_out:
        _emit_json(final)
    else:
        dur = f", {final['duration_ms'] / 1000:.0f} s" if final.get("duration_ms") is not None else ""
        typer.echo(f"Call {final['state']}{dur}")
    log.debug("call finished: %s", final)


@app.command()
def msg(
    text: Annotated[str, typer.Argument(help="Message text (max 4000 chars).")],
    reply_to: Annotated[Optional[str], typer.Option("--reply-to", help="msg_id or call_id this answers.")] = None,
    json_out: JsonOpt = False,
) -> None:
    """Send a message to the phone. Prints the msg_id."""
    s = _settings()
    with _client(s) as c:
        try:
            m = c.post_message(text, reply_to=reply_to)
        except RelayError as e:
            raise _fail(str(e)) from None
    store = Store(s.db_path)
    store.upsert_message(m["msg_id"], "agent", m["text"], m["created_at"], m.get("reply_to"))
    store.close()
    if json_out:
        _emit_json({"msg_id": m["msg_id"]})
    else:
        typer.echo(m["msg_id"])


@app.command()
def replies(
    since: Annotated[
        Optional[str], typer.Option("--since", help="Show all replies since: 10m, 2h, 1d, epoch ms or ISO date.")
    ] = None,
    all_: Annotated[bool, typer.Option("--all", help="Show all replies, not just new ones.")] = False,
    peek: Annotated[bool, typer.Option("--peek", help="Don't mark the replies as seen.")] = False,
    limit: Annotated[int, typer.Option("--limit", min=1, max=500)] = 100,
    json_out: JsonOpt = False,
) -> None:
    """Show the user's replies. By default only new ones (not shown before), which are then marked as seen."""
    s = _settings()
    store = Store(s.db_path)
    with _client(s) as c:
        try:
            catch_up(c, store)
        except RelayError as e:
            raise _fail(str(e)) from None

        since_ms = parse_since(since) if since else None
        undelivered_only = since is None and not all_
        rows = store.replies(since=since_ms, undelivered_only=undelivered_only, limit=limit)
        if rows and not peek:
            store.mark_delivered([r["msg_id"] for r in rows], _now_ms())
            for r in rows:
                if r["read_at"] is None:
                    try:
                        c.mark_read(r["msg_id"])
                    except RelayError:
                        pass  # best effort; the read receipt is cosmetic
    store.close()

    out = [
        {"msg_id": r["msg_id"], "text": r["text"], "created_at": r["created_at"], "reply_to": r["reply_to"]}
        for r in rows
    ]
    if json_out:
        _emit_json({"replies": out})
        return
    if not out:
        typer.echo("No new replies." if undelivered_only else "No replies.")
        return
    for r in out:
        typer.echo(f"[{_fmt_ts(r['created_at'])}] {r['text']}")


@app.command()
def status(json_out: JsonOpt = False) -> None:
    """Relay connection and paired devices."""
    s = _settings()
    with _client(s) as c:
        try:
            st = c.status()
            devs = c.list_devices()
        except RelayError as e:
            if json_out:
                _emit_json({"relay_url": s.relay_url, "reachable": False, "error": str(e)})
            raise _fail(str(e)) from None
    if json_out:
        _emit_json({"relay_url": s.relay_url, "reachable": True, **st, "devices": devs})
        return
    typer.echo(f"Relay:       {s.relay_url} ({st['relay_id']}, v{st['version']})")
    typer.echo(f"Agent name:  {st['agent_name']}")
    typer.echo(f"Daemon:      {'connected (serve running)' if st['agent_online'] else 'not connected'}")
    typer.echo(f"Push:        {st['push_provider']}")
    if not devs:
        typer.echo("Devices:     none — run `agentring pair`")
    for d in devs:
        seen = _fmt_ts(d["last_seen_at"]) if d.get("last_seen_at") else "never"
        push = "push ok" if d["has_push_token"] else "NO push token"
        typer.echo(f"Device:      {d['name']} ({d['device_id']}) — {push}, last seen {seen}")


@devices_app.callback(invoke_without_command=True)
def devices_list(
    ctx: typer.Context,
    include_revoked: Annotated[bool, typer.Option("--include-revoked")] = False,
    json_out: JsonOpt = False,
) -> None:
    """List paired devices."""
    if ctx.invoked_subcommand:
        return
    s = _settings()
    with _client(s) as c:
        try:
            devs = c.list_devices(include_revoked=include_revoked)
        except RelayError as e:
            raise _fail(str(e)) from None
    if json_out:
        _emit_json({"devices": devs})
        return
    if not devs:
        typer.echo("No devices paired.")
    for d in devs:
        state = f"revoked {_fmt_ts(d['revoked_at'])}" if d.get("revoked_at") else "active"
        typer.echo(f"{d['device_id']}  {d['name']:<24} paired {_fmt_ts(d['created_at'])}  {state}")


def _ai_call(reason: str, urgent: bool, agent_name: str | None, instructions: str | None, mcp: list[str] | None,
             tools: str | None, model: str | None, voice: str | None, agents_file: str | None, fallback: bool,
             json_out: bool, provider: str | None = None) -> None:
    from .voice import CallInfo

    s = _settings()
    client = _client(s)

    async def run() -> Any:
        built = await _build_ai(instructions, mcp, tools, model, voice, agents_file, provider)
        agent = built.agent
        try:
            created = await asyncio.to_thread(
                client.create_call, reason, priority="urgent" if urgent else "normal", agent_name=agent_name
            )
        except RelayError as e:
            raise _fail(str(e)) from None
        if not json_out:
            typer.echo(f"Calling… {created['call']['call_id']} (Ctrl+C to hang up)")
        stop = asyncio.Event()
        _signals(stop)
        try:
            result = await agent.run(CallInfo(created["call"]["call_id"], reason), created["join"], relay=client, stop=stop)
            if fallback and not result.answered and not stop.is_set():
                from .voice.quick import missed_call_message

                try:
                    result.fallback_msg_id = await asyncio.to_thread(missed_call_message, client, result.call_id, reason)
                except RelayError as e:
                    logging.getLogger("agentring").warning("could not send the missed-call message: %s", e)
            if built.consultations and built.consultations.pending and not stop.is_set():
                if not json_out:
                    typer.echo("Waiting for your agents' answers; they will arrive as messages (Ctrl+C to stop)…")
                stop_wait = asyncio.create_task(stop.wait())
                drain = asyncio.create_task(built.consultations.drain())
                await asyncio.wait({stop_wait, drain}, return_when=asyncio.FIRST_COMPLETED)
                stop_wait.cancel()
                drain.cancel()
            return result
        finally:
            await built.aclose()

    try:
        result = asyncio.run(run())
    finally:
        client.close()
    if json_out:
        from dataclasses import asdict

        _emit_json(asdict(result))
    else:
        _print_result(result)


@devices_app.command("revoke")
def devices_revoke(device_id: Annotated[str, typer.Argument(help="Device id (dev_...).")]) -> None:
    """Revoke a device: its credentials stop working immediately."""
    s = _settings()
    with _client(s) as c:
        try:
            c.revoke_device(device_id)
        except RelayError as e:
            raise _fail(str(e)) from None
    typer.echo(f"Revoked {device_id}")


@agents_app.callback(invoke_without_command=True)
def agents_list(
    ctx: typer.Context,
    agents_file: Annotated[Optional[str], typer.Option("--agents", help="agents.yaml (default ~/.agentring/agents.yaml).")] = None,
    json_out: JsonOpt = False,
) -> None:
    """List the agents and MCP servers in agents.yaml (and check the file)."""
    if ctx.invoked_subcommand is not None:
        ctx.obj = agents_file  # `agentring agents --agents X ask ...`
        return
    cfg = _agents_config(agents_file, required=True)
    if json_out:
        from dataclasses import asdict

        _emit_json(asdict(cfg))
        return
    for a in cfg.agents:
        where = f"  (in {a.cwd})" if a.cwd else ""
        typer.echo(f"{a.name}: {a.description}\n  $ {' '.join(a.command)}{where}")
    for m in cfg.mcp:
        typer.echo(f"MCP {m.url}" + (f"  tools: {', '.join(m.tools)}" if m.tools is not None else "  (all tools)"))
    if not cfg.agents and not cfg.mcp:
        typer.echo("agents.yaml is empty.")


@agents_app.command("ask")
def agents_ask(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The agent's name in agents.yaml.")],
    task: Annotated[str, typer.Argument(help="What to ask it, as the voice AI would.")],
    agents_file: Annotated[Optional[str], typer.Option("--agents", help="agents.yaml (default ~/.agentring/agents.yaml).")] = None,
) -> None:
    """Ask one agent something without a call: checks that consult_agent will work."""
    cfg = _agents_config(agents_file or ctx.obj, required=True)
    agent = next((a for a in cfg.agents if a.name == name), None)
    if agent is None:
        raise _fail(f"no agent {name!r}; agents: {', '.join(a.name for a in cfg.agents) or 'none'}")
    try:
        typer.echo(asyncio.run(agent.ask(task)))
    except (OSError, RuntimeError, TimeoutError) as e:
        raise _fail(str(e)) from None


@voice_app.command("bench")
def voice_bench(
    provider: Annotated[Optional[str], typer.Option("--provider", help="gemini, openai, grok, phonic, openrouter "
                                                    "or local (default AGENTRING_VOICE_PROVIDER, else gemini).")] = None,
    model: Annotated[Optional[str], typer.Option("--model", help="The provider's model (default AGENTRING_VOICE_MODEL, "
                                                 "else the provider's default).")] = None,
    voice: Annotated[Optional[str], typer.Option("--voice", help="The provider's voice.")] = None,
    runs: Annotated[int, typer.Option("--runs", min=1, max=20, help="Sessions per prompt.")] = 3,
    lang: Annotated[str, typer.Option("--lang", help="Language of the spoken prompts: en or es.")] = "en",
    prompts: Annotated[Optional[str], typer.Option("--prompts", help="Directory with your own recordings "
                                                   "(chat.wav, time.wav, chain.wav, consult.wav; 16-bit PCM) "
                                                   "instead of the system's text-to-speech.")] = None,
    out: Annotated[Optional[str], typer.Option("--out", help="Keep each session's audio (WAV) and results.jsonl here.")] = None,
    instructions: Annotated[Optional[str], typer.Option("--instructions", help="System prompt instead of the one "
                                                        "`call --ai` uses, or @file.")] = None,
    json_out: JsonOpt = False,
) -> None:
    """Time a voice provider on the agentring phone-call test: 4 spoken prompts, the same demo tools.

    Reports, per prompt, the median time from the end of speech to the first word, how often the right tools were called, and how often it spoke before a tool answered. Uses the provider's real API (and its minutes): about 12 short sessions with --runs 3.
    """
    from pathlib import Path

    try:
        from .voice import bench
    except ImportError:
        raise _fail("voice support is not installed: install agentring with the [voice] extra") from None
    from .voice.providers import VoiceConfigError, resolve_voice

    if lang not in bench.PROMPTS:
        raise _fail(f"--lang: one of {', '.join(bench.PROMPTS)}")
    try:
        choice = resolve_voice(provider, model, voice)
    except VoiceConfigError as e:
        raise _fail(str(e)) from None
    out_dir = Path(out).expanduser() if out else None
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
    try:
        files = bench.prompt_files(Path(prompts).expanduser()) if prompts else bench.speak_prompts(lang, bench.temp_dir())
    except (OSError, RuntimeError, ValueError) as e:
        raise _fail(str(e)) from None
    where = f" at {choice.url}" if choice.url else ""
    if not json_out:
        typer.echo(f"{choice.provider.label} ({choice.model}){where}: {len(bench.SCENARIOS)} prompts x {runs}")

    def progress(s: Any) -> None:
        if json_out:
            return
        took = f"{s.first_voice_s:.2f} s" if s.first_voice_s is not None else "no voice"
        tools = ", ".join(s.tools) or "no tools"
        typer.echo(f"  {s.scenario:<8} #{s.run + 1}  {took:<9} {tools}{'  ' + s.error if s.error else ''}")

    from .voice.quick import read_instructions

    try:
        text = read_instructions(instructions) if instructions else None
    except OSError as e:
        raise _fail(f"cannot read the instructions: {e}") from None
    sessions = asyncio.run(bench.run_bench(choice.factory(), files, runs=runs, out=out_dir, instructions=text,
                                           on_session=progress))
    summ = bench.summary(sessions)
    if json_out:
        typer.echo(json.dumps({"provider": choice.provider.name, "model": choice.model, "url": choice.url,
                               "runs": runs, "lang": lang, "summary": summ}, ensure_ascii=False, indent=2))
        return
    typer.echo("")
    typer.echo(f"{'prompt':<9}{'first voice':>12}{'right tools':>13}{'spoke before tool':>19}")
    for name, r in summ.items():
        fv = f"{r['first_voice_s']:.2f} s" if r["first_voice_s"] is not None else "-"
        typer.echo(f"{name:<9}{fv:>12}{r['tools_ok']:>13}{(r['spoke_before_tool'] or '-'):>19}")
    if out_dir:
        typer.echo(f"\nAudio and results.jsonl in {out_dir}")


@app.command()
def mcp(
    agent_name: Annotated[Optional[str], typer.Option("--agent-name", help="Caller name the phone shows for this agent's calls.")] = None,
    device: Annotated[Optional[list[str]], typer.Option("--device", help="Ring only this phone (device id); repeat for several.")] = None,
) -> None:
    """Run as an MCP server over stdio, for agents: `claude mcp add agentring -- agentring mcp`."""
    from .mcp_server import run_stdio

    try:
        settings = load_settings()
    except ConfigError as e:
        # Start anyway: the agent sees the tools and learns from the first call what is missing.
        typer.echo(f"agentring mcp: {e}", err=True)
        run_stdio(None, not_configured=str(e))
        return
    run_stdio(settings, agent_name=agent_name, device_ids=device or None)


@app.command("mcp-http")
def mcp_http(
    host: Annotated[Optional[str], typer.Option("--host", help="Address to bind (default AGENTRING_MCP_HOST, else 127.0.0.1).")] = None,
    port: Annotated[Optional[int], typer.Option("--port", help="Port (default AGENTRING_MCP_PORT, else 8790).")] = None,
    relay_url: Annotated[Optional[str], typer.Option("--relay-url", help="The relay every API key is used against "
                                                     "(default AGENTRING_RELAY_URL). With a hub (AGENTRING_HUB_ADMIN_URL), "
                                                     "the relay's internal address.")] = None,
    data_dir: Annotated[Optional[str], typer.Option("--data-dir", help="Per-user state (default AGENTRING_MCP_DATA_DIR, "
                                                    "else ~/.agentring/mcp-http).")] = None,
    max_calls: Annotated[Optional[int], typer.Option("--max-calls", help="Voice calls at once, all users together "
                                                     "(default AGENTRING_MCP_MAX_CALLS, else 4).")] = None,
    max_body: Annotated[Optional[int], typer.Option("--max-body", help="Largest request body in bytes "
                                                    "(default AGENTRING_MCP_MAX_BODY, else 1 MiB).")] = None,
    allow_origin: Annotated[Optional[list[str]], typer.Option("--allow-origin", help="Browser Origin allowed to use "
                                                              "/mcp, repeatable; '*' = any (default "
                                                              "AGENTRING_MCP_ALLOWED_ORIGINS, comma-separated; else none).")] = None,
    oauth_resource_metadata: Annotated[Optional[str], typer.Option("--oauth-resource-metadata", help="OAuth: the "
                                                                   "protected-resource metadata URL (RFC 9728) that 401s "
                                                                   "point clients at (default "
                                                                   "AGENTRING_OAUTH_RESOURCE_METADATA; else none).")] = None,
) -> None:
    """Run as a remote MCP server (Streamable HTTP at /mcp) for many users; each sends its relay API key."""
    from pathlib import Path

    from .mcp_http import HttpConfig, run_http

    try:
        cfg = HttpConfig.from_env(host=host, port=port, relay_url=relay_url, data_dir=Path(data_dir) if data_dir else None,
                                  max_calls=max_calls, max_body=max_body, allowed_origins=allow_origin or None,
                                  oauth_resource_metadata=oauth_resource_metadata)
    except ConfigError as e:
        raise _fail(str(e)) from None
    run_http(cfg)


def _describe(event: dict[str, Any]) -> str | None:
    t = event.get("type")
    if t == "msg.new":
        who = "you" if event["from"] == "agent" else "user"
        return f"msg.new {event.get('msg_id', '')} from {who} ({len(event.get('text') or '')} chars)"
    if t == "msg.read":
        return f"msg.read {event['msg_id']} by {event['by']}"
    if t == "ws.hello":
        return None
    return t


@app.command()
def serve(
    ai: Annotated[bool, typer.Option("--ai", help="Answer calls from the phone with a voice AI (see --provider).")] = False,
    provider: ProviderOpt = None,
    instructions: InstructionsOpt = None,
    mcp: McpOpt = None,
    tools: ToolsOpt = None,
    model: ModelOpt = None,
    voice: Annotated[Optional[str], typer.Option("--voice", help="--ai: the model's voice (e.g. Charon, marin).")] = None,
    agents_file: AgentsFileOpt = None,
) -> None:
    """Run the daemon: keeps a live connection to the relay. With --ai, answers the phone's calls with a voice AI."""
    s = _settings()
    store = Store(s.db_path)
    client = _client(s)
    log = logging.getLogger("agentring")

    calls: set[asyncio.Task] = set()
    voice_agent: Any = None

    async def answer(e: dict[str, Any], stop: asyncio.Event) -> None:
        from .voice import accept_incoming

        if calls - {asyncio.current_task()}:
            log.info("already on a call; not answering %s", e["call_id"])
            return
        accepted = await asyncio.to_thread(accept_incoming, client, e)
        if not accepted:
            return
        info, join = accepted
        log.info("answering %s", info.call_id)
        r = await voice_agent.run(info, join, relay=client, stop=stop)
        log.info("call %s: %s, %d s, %d turns", info.call_id, r.end_reason, r.duration_s, len(r.transcript))

    def on_event(e: dict[str, Any], stop: asyncio.Event | None = None) -> None:
        d = _describe(e)
        if d:
            log.info(d)
        if e.get("type") == "msg.new":
            log.debug("msg.new text: %s", e.get("text"))  # message text stays out of production logs
        if voice_agent is not None and stop is not None and e.get("type") == "call.invite":
            from .voice import is_incoming_call

            if is_incoming_call(e):
                t = asyncio.get_running_loop().create_task(answer(e, stop))
                calls.add(t)
                t.add_done_callback(calls.discard)

    async def main() -> None:
        nonlocal voice_agent
        stop = asyncio.Event()
        _signals(stop)
        built: Any = None
        if ai:
            built = await _build_ai(instructions, mcp, tools, model, voice, agents_file, provider)
            voice_agent = built.agent
            log.info("answering calls with %d tools", len(voice_agent.tools))
        log.info("agentring %s serving; relay %s", __version__, s.relay_url)
        try:
            await run_ws(client, s.api_key, store, lambda e: on_event(e, stop), stop=stop)
            await asyncio.gather(*calls, return_exceptions=True)
        finally:
            if built is not None:
                await built.aclose()

    try:
        asyncio.run(main())
    except FatalSyncError as e:
        raise _fail(str(e)) from None
    finally:
        client.close()
        store.close()
    log.info("stopped")


@app.command()
def connect(
    harness: Annotated[str, typer.Argument(help="The agent harness to connect: openclaw or hermes.")],
    url: Annotated[Optional[str], typer.Option(
        "--url", help="Use a remote MCP server instead of the local one, e.g. https://agentring.io/mcp. "
        "The API key comes from AGENTRING_API_KEY (or this machine's agentring config).")] = None,
    skill: Annotated[bool, typer.Option("--skill/--no-skill", help="Install the agentring skill.")] = True,
    consult: Annotated[bool, typer.Option(
        "--consult/--no-consult", help="Add the harness to agents.yaml, so the voice AI can consult it on a call "
        "(local MCP only).")] = True,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would change; change nothing.")] = False,
    json_out: JsonOpt = False,
) -> None:
    """Connect OpenClaw or Hermes: MCP server, skill and agents.yaml. Safe to run again."""
    from dataclasses import asdict

    from .config import secret
    from .connect import ConnectError, connect as do_connect

    api_key = None
    if url:
        api_key = secret("AGENTRING_API_KEY")
        if not api_key:
            raise _fail("--url needs the API key: set AGENTRING_API_KEY (ak_…), e.g. "
                        "`AGENTRING_API_KEY=ak_... agentring connect hermes --url …`")
    try:
        steps = do_connect(harness.lower(), url=url, api_key=api_key, skill=skill, consult=consult, dry_run=dry_run)
    except ConnectError as e:
        raise _fail(str(e)) from None
    if json_out:
        _emit_json({"harness": harness.lower(), "dry_run": dry_run, "steps": [asdict(s) for s in steps]})
        return
    for s in steps:
        typer.echo(f"{s.what:<20} {s.status:<12} {s.detail}".rstrip())
    if dry_run:
        return
    if harness.lower() == "openclaw":
        typer.echo("\nOpenClaw picks it up on the next turn. Check: openclaw mcp probe agentring")
    else:
        typer.echo("\nIn Hermes, run /reload-mcp or start a new session. Check: hermes mcp test agentring")
    if consult and not url:
        limits = ("OpenClaw runs commands without asking unless you set exec approvals."
                  if harness.lower() == "openclaw" else
                  "Use Hermes 1.0 or later: older versions approve every command in this mode.")
        typer.echo("\nNote: on a call, the voice AI can ask it to do anything it can do on this computer. "
                   f"{limits}\nTo limit it, see docs/agents.md; to take it out of calls, delete it from "
                   "agents.yaml (or connect with --no-consult).")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
