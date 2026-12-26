"""agentring as an MCP server: lets any MCP-capable agent message and call the user.

    claude mcp add agentring -- agentring mcp                                  # stdio
    claude mcp add --transport http agentring https://host/mcp \\
        --header "Authorization: Bearer ak_..."                                 # mcp_http.py

This module holds what both transports share, the tools (`AgentringTools`) and the
JSON-RPC handling (`handle_rpc`), and the stdio transport: a small JSON-RPC 2.0 loop over
stdin/stdout (newline-delimited). No SDK, like the voice side. Logs go to stderr: stdout
carries only protocol messages.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import os
import re
import sys
import unicodedata
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import __version__
from .config import Settings, home_dir
from .relay_client import RelayClient, RelayError
from .store import Store
from .sync import catch_up

log = logging.getLogger("agentring.mcp")

# Why the user's phone could not ring, by the relay's end_reason for a missed call.
CANNOT_RING_NOTES = {
    "do_not_disturb": "The phone did not ring: Do Not Disturb or a Focus mode is on, so the phone silenced "
                      "the call. Tell the user in writing, or try again later.",
    "blocked": "The phone did not ring: it blocks calls from this caller.",
    "unavailable": "The phone got the call but could not ring it.",
}

# Newest first. 2025-11-25 needs nothing new from a tools-only server: argument errors are
# already tool results with isError, and the HTTP server checks Origin. Hermes sends it.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = (
    "agentring reaches the user on their phone. Use send_message for anything that can wait and get_replies "
    "to read their answers (wait_s to wait for one). Use call only when it is urgent or a conversation is "
    "really needed: the phone rings and a voice AI talks to the user for you, then you get the transcript."
)

CALLER_NAME_MAX = 64  # the relay's limit on a call's agent_name
REASON_MAX = 500  # the relay's limit on a call's reason
CONTEXT_MAX = 8000  # what the calling agent tells the voice AI; it goes into the voice AI's instructions
TEXT_MAX = 4000  # the relay's limit on a message
VOICE_MAX = 64
ID_MAX = 128  # reply_to: a msg_id or call_id
UNANSWERED_UNDER_S = 5  # a call hung up this soon counts as unanswered, as on the relay
LOUD_UNANSWERED_PER_HOUR = 8  # from here on, no taking the last shared line (see CallSlots)
MAX_LAST_SENT = 100  # sessions of one user whose last message is remembered

TOOLS: list[dict[str, Any]] = [
    {
        "name": "send_message",
        "description": "Send a text message to the user's phone (it shows as a notification they can reply to).",
        "inputSchema": {"type": "object", "properties": {
            "text": {"type": "string", "maxLength": TEXT_MAX, "description": "The message, max 4000 characters."},
            "reply_to": {"type": "string", "maxLength": ID_MAX, "description": "Optional msg_id or call_id this answers."},
        }, "required": ["text"]},
    },
    {
        "name": "get_replies",
        "description": ("The user's new replies (each one is returned once). With wait_s, waits up to that many "
                        "seconds for a reply if there is none yet. `answers_msg_id` is the message each reply answers: "
                        "a yes is permission only for what that message asked, if you sent it (send_message gave you "
                        "its msg_id). `answers_last_message` says whether that is your last one; null: compare the ids."),
        "inputSchema": {"type": "object", "properties": {
            "wait_s": {"type": "integer", "minimum": 0, "maximum": 3600,
                       "description": "Seconds to wait for a reply (default 0: return at once)."},
        }},
    },
    {
        "name": "call",
        "description": ("Call the user's phone; it rings like a real call. When they answer, a voice AI tells them "
                        "why you are calling, talks with them, and hangs up when done. Returns the transcript. "
                        "Blocks until the call ends (or nobody answers, ~30 s of ringing; then the reason and context "
                        "are sent as a message, `fallback_msg_id`: read replies with get_replies; not when this "
                        "server rings only some phones: then nothing is sent and `fallback_msg_id` is null)."),
        "inputSchema": {"type": "object", "properties": {
            "reason": {"type": "string", "maxLength": REASON_MAX,
                       "description": "Why you are calling, one sentence; shown on the phone."},
            "context": {"type": "string", "maxLength": CONTEXT_MAX,
                        "description": ("What the voice AI should know, tell or ask the user (it knows nothing "
                                        "else about your work), max 8000 characters.")},
            "urgent": {"type": "boolean", "description": "Ring like an alarm, bypassing Do Not Disturb if allowed."},
            "caller_name": {"type": "string", "maxLength": CALLER_NAME_MAX,
                            "description": "Caller name the phone shows, e.g. \"Claude Code\" (default: the server's)."},
            "voice": {"type": "string", "maxLength": VOICE_MAX, "description": ("The voice AI's voice: \"male\", \"female\" or one of the "
                                                         "voice provider's voice names (default: the one the user picked in the app, "
                                                         "else the server's).")},
        }, "required": ["reason"]},
    },
    {
        "name": "status",
        "description": "Whether the relay is reachable and which phones are paired.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


NOT_AN_ANSWER = ("Not every reply here is known to answer your last message (answers_last_message false: it doesn't; null: "
                 "this server can't tell which one was yours). answers_msg_id is the message the user had last got when "
                 "they wrote it. A yes counts for what that message asked, if it is one you sent (send_message gave you "
                 "its msg_id); don't take it as permission for anything else: for that, wait for a yes or ask again.")


class ToolError(Exception):
    """Reported to the agent as a tool error (isError), not a protocol error."""


def check_text(name: str, value: Any, limit: int, *, required: bool = False) -> str | None:
    """A free-text tool argument: a string of at most `limit` characters (None if optional and absent)."""
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value.strip()):
        raise ToolError(f"{name} must be a{' non-empty' if required else ''} string")
    if len(value) > limit:
        raise ToolError(f"{name} is longer than {limit} characters ({len(value)}); shorten it")
    return value


def one_line(text: str) -> str:
    """`text` without control or format characters (newlines, bidi overrides...), spaces collapsed:
    for short labels that end up in other people's prompts and screens, like a caller name."""
    kept = "".join(" " if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") else ch for ch in text)
    return re.sub(r"\s+", " ", kept).strip()


def finite_float(raw: str) -> float:
    """`parse_float` for json.loads: 1e999 is not a number we take (int() of it raises)."""
    f = float(raw)
    if not math.isfinite(f):
        raise ValueError("number out of range")
    return f


def no_constants(name: str) -> Any:
    """`parse_constant` for json.loads: NaN and Infinity are not JSON."""
    raise ValueError(f"{name} is not valid JSON")


MAX_JSON_DEPTH = 128  # protocol messages are a few levels deep


def parse_json(data: str | bytes) -> Any:
    """Strict JSON for protocol messages. ValueError for anything that is not, including input
    nested too deeply to parse (RecursionError) and non-finite numbers."""
    try:
        value = json.loads(data, parse_float=finite_float, parse_constant=no_constants)
    except RecursionError:
        raise ValueError("nested too deeply") from None
    # Whether the decoder hits the recursion limit depends on Python and the platform: check the
    # depth ourselves, so deep input is a parse error everywhere.
    stack = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            raise ValueError("nested too deeply")
        if isinstance(node, dict):
            stack.extend((v, depth + 1) for v in node.values())
        elif isinstance(node, list):
            stack.extend((v, depth + 1) for v in node)
    return value


class _Busy:
    """A thread-safe counter used as a context manager around worker-thread work."""

    def __init__(self) -> None:
        self.n = 0
        self._lock = threading.Lock()

    def __enter__(self) -> _Busy:
        with self._lock:
            self.n += 1
        return self

    def __exit__(self, *exc: object) -> None:
        with self._lock:
            self.n -= 1


class CallSlots:
    """A cap on concurrent voice calls, shared by every user of one server (each call holds a
    voice AI session and its audio). `reserved` of them only priority users can take (hosted:
    paid plans), so free accounts can't hold every line. The last of the others is not for users
    whose recent calls went unanswered (`quiet=False`): a call holds its line while it rings, so
    ringing phones nobody picks up can't keep everybody else out. Used from the event loop only."""

    def __init__(self, limit: int, reserved: int = 0):
        self.limit = max(0, limit)
        self.reserved = min(max(0, reserved), self.limit)
        self.used = 0

    def _shared(self, quiet: bool) -> int:
        """How many calls may be on before a user without priority is refused."""
        shared = self.limit - self.reserved
        return shared if quiet or shared < 2 else shared - 1

    def needs_priority(self, quiet: bool = True) -> bool:
        """Whether only a priority user could get a slot now."""
        return self._shared(quiet) <= self.used < self.limit

    def try_acquire(self, priority: bool = True, quiet: bool = True) -> bool:
        if self.used >= (self.limit if priority else self._shared(quiet)):
            return False
        self.used += 1
        return True

    def release(self) -> None:
        self.used = max(0, self.used - 1)


def quota_note(upgrade_url: str | None) -> str:
    """What the agent reads when the user's hosted plan ran out (`quota_exceeded`, or a call
    the relay ended because the month's minutes were used up)."""
    note = "The user's agentring plan limit is reached."
    if upgrade_url:
        note += f" They can upgrade to Pro at {upgrade_url} ; tell them, with this link."
    return note


def with_upgrade_hint(minutes_low: str, upgrade_url: str | None) -> str:
    """The voice AI's "minutes running out" note, plus where to get more (the site, said aloud)."""
    host = urlsplit(upgrade_url).hostname if upgrade_url else None
    if not minutes_low or not host:
        return minutes_low
    return f"{minutes_low} Also say they can get more call minutes with Pro on {host.removeprefix('www.')}."


class AgentringTools:
    """The MCP tools for one relay (one user). Transport-agnostic: the stdio server has one,
    the HTTP server one per tenant.

    `store` mirrors the relay's messages and remembers which replies get_replies already
    returned. `agents_file` (agents.yaml) gives the voice AI the user's agents and MCP
    servers on calls; None = none (the HTTP server never runs local commands for its users).
    `call_slots` caps voice calls across instances. `before_tool` gates the voice AI's tools on
    calls (see `VoiceAgent`); the default is `confirm_first` (`after_user_speech` with `confirm: false`
    in agents.yaml), because `context` comes from the calling agent, which may be passing on text it
    read elsewhere: nothing runs on that text alone, and the user hears what will run first.
    `upgrade_url` (hosted relays) is where the user can raise their plan's limits; it goes into
    quota errors."""

    def __init__(self, client: RelayClient, store: Store, *, relay_url: str | None = None, poll_s: float = 2.0,
                 agent_name: str | None = None, device_ids: list[str] | None = None,
                 agents_file: Path | None = None, call_slots: CallSlots | None = None, before_tool: Any = None,
                 upgrade_url: str | None = None):
        self.client = client
        self.store = store
        self.relay_url = relay_url or client.relay_url
        self.agent_name = agent_name  # caller name on the phone; None = the relay's
        self.device_ids = device_ids  # ring only these phones; None = every paired phone
        self.agents_file = agents_file
        self.call_slots = call_slots
        self.before_tool = before_tool
        self.upgrade_url = upgrade_url
        self.poll_s = poll_s
        # The relay client a phone call runs with, once it is about to be placed (after its
        # arguments, the call lock and a call slot): the HTTP server mints a token of its own for
        # it in hub mode. None = this request's client.
        self.call_client: Callable[[], Awaitable[RelayClient]] | None = None
        # Whether this user may take the call slots kept for priority users (hub mode: the
        # tenant's `priority`). None = no such distinction: every slot is theirs.
        self.call_priority: Callable[[], Awaitable[bool]] | None = None
        # The relay address `status` shows, when `relay_url` is internal (hub mode); and whether
        # relay connection errors keep their details (URL, network error) to the server's log.
        self.public_relay_url: str | None = None
        self.hide_relay_details = False
        # Which agent is asking: the HTTP server sets the request's MCP session (None: it has none), over
        # stdio there is one. And the last message each has sent, to tell whether a reply answers it.
        self.session: str | None = ""
        self._last_sent: dict[str, str] = {}
        self._unanswered: list[float] = []  # when this user's calls of the last hour that nobody answered ended
        self._call_lock = asyncio.Lock()
        self._db = threading.Lock()  # tool calls run concurrently, each in a thread
        self._busy = _Busy()  # worker threads still running (also ones whose request was cancelled)

    @classmethod
    def from_settings(cls, settings: Settings, **kw: Any) -> AgentringTools:
        """The local daemon's relay, store and agents.yaml (what `agentring mcp` uses)."""
        kw.setdefault("agents_file", home_dir() / "agents.yaml")
        kw.setdefault("upgrade_url", os.environ.get("AGENTRING_UPGRADE_URL") or None)
        return cls(RelayClient(settings.relay_url, settings.api_key), Store(settings.db_path),
                   relay_url=settings.relay_url, **kw)

    def close(self) -> None:
        self.client.close()
        self.close_store()

    def close_store(self) -> None:
        with self._db:  # a cancelled request's thread may still read it: closing it then crashes Python
            self.store.close()

    async def send_message(self, text: str, reply_to: str | None = None) -> dict[str, Any]:
        check_text("text", text, TEXT_MAX, required=True)
        check_text("reply_to", reply_to, ID_MAX)
        m = await asyncio.to_thread(self.client.post_message, text, reply_to=reply_to)
        await asyncio.to_thread(self._record_sent, m)  # not on the event loop: get_replies may hold the lock
        return {"msg_id": m["msg_id"]}

    def _record_sent(self, m: dict[str, Any]) -> None:
        with self._db:
            self.store.upsert_message(m["msg_id"], "agent", m["text"], m["created_at"], m.get("reply_to"))
        self._note_sent(m["msg_id"])

    def _note_sent(self, msg_id: str) -> None:
        if self.session is None:
            return
        with self._db:
            self._last_sent.pop(self.session, None)
            self._last_sent[self.session] = msg_id
            if len(self._last_sent) > MAX_LAST_SENT:
                del self._last_sent[next(iter(self._last_sent))]

    @property
    def busy(self) -> bool:
        """A worker thread still uses the store or a client (see `with_client`)."""
        return self._busy.n > 0

    def with_client(self, client: RelayClient, relay_url: str | None = None) -> AgentringTools:
        """The same tools (store, locks, call slot) with another relay client: the HTTP server
        gives each request the client of the key it came with."""
        view = copy.copy(self)
        view.client = client
        view.relay_url = relay_url or client.relay_url
        return view

    def _new_replies(self, cancelled: threading.Event | None = None) -> list[dict[str, Any]]:
        with self._busy:
            return self._take_replies(cancelled)

    def _take_replies(self, cancelled: threading.Event | None = None) -> list[dict[str, Any]]:
        # _db guards the store only. Held across a relay request, it would park this tenant's
        # waiting threads in the pool the HTTP server shares with every other tenant.
        catch_up(self.client, self.store, lock=self._db)
        with self._db:  # claiming replies is one step: each is returned once
            rows = self.store.replies(since=None, undelivered_only=True, limit=100)
            if cancelled is not None and cancelled.is_set():
                return []  # nobody will get them: leave them for the next get_replies
            # The message a reply answers: the one it says or, as most apps don't, the last one the user
            # had got when they wrote it. Whether that is this agent's last is only known if it sent one
            # in this session; other agents of the user may have sent it.
            last = self._last_sent.get(self.session) if self.session is not None else None
            answers = {r["msg_id"]: r["reply_to"] or self.store.last_agent_message(before=r["msg_id"]) for r in rows}
            now = int(time.time() * 1000)
            if rows:
                self.store.mark_delivered([r["msg_id"] for r in rows], now)
        for r in rows:
            if r["read_at"] is None:
                try:
                    self.client.mark_read(r["msg_id"])
                except RelayError:
                    pass  # the read receipt is cosmetic
        return [{"msg_id": r["msg_id"], "text": r["text"], "reply_to": r["reply_to"],
                 "at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["created_at"] / 1000)),
                 "age_s": max(0, (now - r["created_at"]) // 1000), "answers_msg_id": to,
                 "answers_last_message": False if to is None else to == last if last else None}
                for r in rows for to in [answers[r["msg_id"]]]]

    async def get_replies(self, wait_s: int = 0) -> dict[str, Any]:
        if isinstance(wait_s, bool) or not isinstance(wait_s, (int, float)) or not math.isfinite(wait_s):
            raise ToolError("wait_s must be a number of seconds")
        deadline = time.monotonic() + max(0, min(int(wait_s), 3600))
        while True:
            cancelled = threading.Event()
            try:
                replies = await asyncio.to_thread(self._new_replies, cancelled)
            except asyncio.CancelledError:
                cancelled.set()  # the thread goes on, but won't mark anything as returned
                raise
            if any(not r["answers_last_message"] for r in replies):
                return {"note": NOT_AN_ANSWER, "replies": replies}
            if replies or time.monotonic() >= deadline:
                return {"replies": replies}
            await asyncio.sleep(self.poll_s)

    async def _user_voice(self) -> str | None:
        """The relay's `voice` (the user's pick); None when unset or the relay can't say."""
        try:
            st = await asyncio.to_thread(self.client.status)
        except (RelayError, httpx.HTTPError) as e:
            log.warning("could not read the user's voice: %s", e)
            return None
        v = st.get("voice") if isinstance(st, dict) else None
        return v if isinstance(v, str) and v else None

    async def client_for_call(self) -> RelayClient:
        """The relay client for a call about to be placed (see `call_client`)."""
        return await self.call_client() if self.call_client is not None else self.client

    async def call(self, reason: str, context: str | None = None, urgent: bool = False,
                   caller_name: str | None = None, voice: str | None = None) -> dict[str, Any]:
        try:
            from .voice import CallInfo
            from .voice.agents import AgentsConfigError, load_agents
            from .voice.quick import (DEFAULT_INSTRUCTIONS, FENCED_ANSWERED, build_agent, call_instructions,
                                      dropped_call_message, missed_call_message)
            from .voice.session import DROPPED_END_REASONS
        except ImportError:
            raise ToolError("voice support is not installed: install agentring with the [voice] extra") from None
        from .voice.providers import VoiceConfigError, pick_voice, resolve_voice

        check_text("reason", reason, REASON_MAX, required=True)
        context = check_text("context", context, CONTEXT_MAX)
        if not isinstance(urgent, bool):
            raise ToolError("urgent must be true or false")
        agent_name = self.agent_name
        if caller_name is not None:
            check_text("caller_name", caller_name, CALLER_NAME_MAX)
            agent_name = one_line(caller_name)  # it reaches the phone's call screen and the voice AI
            if not agent_name:
                raise ToolError("caller_name must be a non-empty string")
        check_text("voice", voice, VOICE_MAX)
        try:  # AGENTRING_VOICE_PROVIDER/_MODEL/_NAME, like `call --ai`
            choice = resolve_voice()
            if voice is not None:
                choice = replace(choice, voice=pick_voice(choice.provider, voice))
        except VoiceConfigError as e:
            raise ToolError(f"calls: {e}") from None
        if voice is None:  # the voice the user picked in the app or on the dashboard, if any
            picked = await self._user_voice()
            if picked:
                try:
                    choice = replace(choice, voice=pick_voice(choice.provider, picked))
                except VoiceConfigError:
                    log.warning("the user's voice %r is not one of %s's; using the default", picked,
                                choice.provider.label)
        agents = None
        if self.agents_file is not None and self.agents_file.exists():
            try:
                agents = load_agents(self.agents_file)
            except AgentsConfigError as e:
                raise ToolError(str(e)) from None
        # Fenced as data: they come from another program, which may pass on text it read elsewhere.
        instructions = DEFAULT_INSTRUCTIONS + "\n\n" + call_instructions(reason, context)
        self._unanswered[:] = [t for t in self._unanswered if t > time.monotonic() - 3600]
        quiet = len(self._unanswered) < LOUD_UNANSWERED_PER_HOUR
        priority = self.call_priority is None
        if self.call_slots is not None and not priority and self.call_slots.needs_priority(quiet):
            priority = await self.call_priority()  # only asked when it matters
        if self._call_lock.locked():
            raise ToolError("already on a call")
        if self.call_slots is not None and not self.call_slots.try_acquire(priority, quiet):
            raise ToolError("busy: this server is on as many calls as it allows; try again in a few minutes, "
                            "or use send_message")
        placed = answered = False
        try:
            async with self._call_lock:
                built = await build_agent(choice, instructions=instructions, agents=agents,
                                          before_tool=self.before_tool)
                p = built.agent.prompts
                built.agent.prompts = replace(p, minutes_low=with_upgrade_hint(p.minutes_low, self.upgrade_url),
                                              answered=FENCED_ANSWERED)
                try:
                    created = await asyncio.to_thread(self.client.create_call, reason,
                                                      priority="urgent" if urgent else "normal",
                                                      agent_name=agent_name, device_ids=self.device_ids)
                    placed = True
                    call_id = created["call"]["call_id"]
                    # Only for a call the relay placed: a refused one (quota, rate limit) costs nothing.
                    try:
                        client = await self.client_for_call()
                    except BaseException:
                        try:
                            await asyncio.to_thread(self.client.end_call, call_id)
                        except Exception as e:
                            log.warning("could not end call %s: %s", call_id, e)
                        raise
                    r = await built.agent.run(CallInfo(call_id, reason, device_ids=self.device_ids),
                                              created["join"], relay=client)
                    answered = r.answered and r.duration_s >= UNANSWERED_UNDER_S
                finally:
                    await built.aclose()  # agents' late answers are stopped; the user got the gist on the call
        finally:
            if placed and not answered:
                self._unanswered.append(time.monotonic())
            if self.call_slots is not None:
                self.call_slots.release()
        # A targeted call is private to its phones, and a message reaches every paired phone.
        dropped = r.answered and r.end_reason in DROPPED_END_REASONS
        if self.device_ids is None and (not r.answered or dropped):
            try:  # nobody answered, or the model's connection died: leave the reason (and context)
                # where the user can reply
                send = dropped_call_message if dropped else missed_call_message
                r.fallback_msg_id = await asyncio.to_thread(send, client, r.call_id, reason, context)
                await asyncio.to_thread(self._note_sent, r.fallback_msg_id)
            except RelayError as e:
                log.warning("could not send the %s message: %s", "dropped-call" if dropped else "missed-call", e)
        out = asdict(r)
        if r.answered and r.end_reason != "end_call":
            note = await self.quota_cutoff_note(r.call_id, client)
            if note:
                out["note"] = note
        elif not r.answered:
            note = await self.cannot_ring_note(r.call_id, client)
            if note:
                out["note"] = note
        out["transcript"] = [{"who": "user" if role == "user" else "voice_ai", "text": t} for role, t in r.transcript]
        return out

    async def cannot_ring_note(self, call_id: str, client: RelayClient | None = None) -> str | None:
        """A note for the agent when the phone got the call but could not ring (the relay's
        `end_reason` for a missed call: Do Not Disturb, a blocked caller...)."""
        try:
            call = await asyncio.to_thread((client or self.client).get_call, call_id)
        except Exception as e:  # only a hint: never let it spoil the call's result
            log.debug("no call state for the note: %s", e)
            return None
        return CANNOT_RING_NOTES.get(call.get("end_reason") or "") if call.get("state") == "missed" else None

    async def quota_cutoff_note(self, call_id: str, client: RelayClient | None = None) -> str | None:
        """A note for the agent when the relay ended the call because the month's minutes ran out."""
        try:
            call = await asyncio.to_thread((client or self.client).get_call, call_id)
        except RelayError:
            return None
        if call.get("end_reason") != "quota":
            return None
        return "The call was cut off: the month's call minutes ran out. " + quota_note(self.upgrade_url)

    async def status(self) -> dict[str, Any]:
        st = await asyncio.to_thread(self.client.status)
        devices = await asyncio.to_thread(self.client.list_devices)
        return {"relay": self.public_relay_url or self.relay_url, "relay_status": st,
                "phones": [{"device_id": d["device_id"], "name": d["name"]} for d in devices]}



# ------------------------------------------------------------------ JSON-RPC (both transports)

TOOL_NAMES = frozenset(t["name"] for t in TOOLS)
# RelayClient errors that name the relay's address (see `hide_relay_details`).
RELAY_TRANSPORT_ERRORS = frozenset({"unreachable", "redirect", "bad_response"})


def valid_id(rid: Any) -> bool:
    """JSON-RPC ids are strings or numbers (null is only for errors)."""
    return isinstance(rid, str) or (isinstance(rid, (int, float)) and not isinstance(rid, bool))


def is_request(m: Any) -> bool:
    """A JSON-RPC request (needs a response); notifications and responses are not."""
    return isinstance(m, dict) and "method" in m and m.get("id") is not None


def bad_request_id(m: Any) -> bool:
    """A request whose id is not a string or number: answered with -32600 and id null."""
    return is_request(m) and not valid_id(m["id"])


def cancelled_request_id(m: Any) -> Any:
    """The requestId of a notifications/cancelled, if it is a usable id."""
    if isinstance(m, dict) and m.get("method") == "notifications/cancelled":
        params = m.get("params")
        rid = params.get("requestId") if isinstance(params, dict) else None
        return rid if valid_id(rid) else None
    return None


def rpc_response(rid: Any, result: Any = None, error: tuple[int, str] | None = None) -> dict[str, Any]:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid}
    if error:
        msg["error"] = {"code": error[0], "message": error[1]}
    else:
        msg["result"] = result
    return msg


def negotiate_version(requested: Any) -> str:
    return requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]


def initialize_result(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "protocolVersion": negotiate_version(params.get("protocolVersion")),
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": "agentring", "version": __version__},
        "instructions": INSTRUCTIONS,
    }


async def call_tool(tools: AgentringTools, name: Any, args: Any) -> dict[str, Any]:
    """Runs one tool; any failure is a tool result with isError (the agent reads it). Cancellation
    propagates: a cancelled request gets no response."""
    try:
        if not isinstance(args, dict):
            raise TypeError("arguments must be an object")
        out = await getattr(tools, name)(**args)
        return {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                "structuredContent": out, "isError": False}
    except TypeError as e:
        return _tool_error(f"bad arguments: {e}")
    except RelayError as e:
        text = str(e)
        if e.code in RELAY_TRANSPORT_ERRORS and getattr(tools, "hide_relay_details", False):
            log.warning("tool %s: %s", name, text)  # the details (relay address, network error) stay here
            text = f"{e.code}: the relay can't be reached right now; try again in a minute"
        if e.code == "quota_exceeded":
            text += " " + quota_note(tools.upgrade_url)
        return _tool_error(text)
    except ToolError as e:
        return _tool_error(str(e))
    except Exception as e:
        log.exception("tool %s failed", name)
        return _tool_error(f"{type(e).__name__}: {e}")


async def handle_rpc(tools: AgentringTools, m: Any) -> dict[str, Any] | None:
    """One JSON-RPC message to its response; None for notifications and responses (transports
    handle `notifications/cancelled` themselves). `tools/call` waits for the tool, which may take
    minutes (`call`)."""
    if not is_request(m):
        return None
    method, rid, params = m["method"], m["id"], m.get("params") or {}
    if not isinstance(params, dict):
        return rpc_response(rid, error=(-32602, "params must be an object"))
    if method == "initialize":
        return rpc_response(rid, initialize_result(params))
    if method == "ping":
        return rpc_response(rid, {})
    if method == "tools/list":
        return rpc_response(rid, {"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name")
        if name not in TOOL_NAMES:
            return rpc_response(rid, error=(-32602, f"unknown tool: {name}"))
        return rpc_response(rid, await call_tool(tools, name, params.get("arguments") or {}))
    return rpc_response(rid, error=(-32601, f"method not found: {method}"))


def _tool_error(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": True}


# ------------------------------------------------------------------ stdio transport


class McpServer:
    """MCP over stdio. `write` gets one JSON message per call (a line on stdout)."""

    def __init__(self, tools: AgentringTools, write: Callable[[str], Awaitable[None] | None]):
        self.tools = tools
        self._write = write
        self._running: dict[Any, asyncio.Task] = {}
        self._lock = asyncio.Lock()

    async def send(self, msg: dict[str, Any]) -> None:
        async with self._lock:
            r = self._write(json.dumps(msg, ensure_ascii=False))
            if asyncio.iscoroutine(r):
                await r

    async def handle(self, line: str) -> None:
        try:
            msg = parse_json(line)
        except ValueError:
            await self.send(rpc_response(None, error=(-32700, "parse error")))
            return
        for m in msg if isinstance(msg, list) else [msg]:
            await self._dispatch(m)

    async def _dispatch(self, m: Any) -> None:
        if bad_request_id(m):
            await self.send(rpc_response(None, error=(-32600, "invalid request: id must be a string or a number")))
            return
        if not is_request(m):
            rid = cancelled_request_id(m)
            t = self._running.get(rid) if rid is not None else None
            if t:
                t.cancel()
            return  # other notifications, a response to us (we send no requests) or junk
        if m["method"] == "tools/call":
            # Each call in its own task: a phone call takes minutes and must not block pings or messages.
            rid = m["id"]
            t = asyncio.create_task(self._respond(m))
            self._running[rid] = t
            t.add_done_callback(lambda _t, rid=rid: self._running.pop(rid, None))
        else:
            await self._respond(m)

    async def _respond(self, m: dict[str, Any]) -> None:
        try:
            resp = await handle_rpc(self.tools, m)
        except asyncio.CancelledError:
            return  # the client cancelled it: no response is expected
        if resp is not None:
            await self.send(resp)

    async def serve(self, read_line: Callable[[], Awaitable[str]]) -> None:
        try:
            while True:
                line = await read_line()
                if not line:
                    break  # stdin closed: the client is gone
                if line.strip():
                    await self.handle(line)
        finally:
            for t in list(self._running.values()):
                t.cancel()
            await asyncio.gather(*self._running.values(), return_exceptions=True)


class NotConfiguredTools:
    """Stands in for the tools when agentring has no relay or API key yet: the server still
    starts and lists its tools (MCP clients and directories inspect a server before anyone
    configures it), and every tool call answers with what to do."""

    upgrade_url = None

    def __init__(self, reason: str):
        self.reason = reason

    def __getattr__(self, name: str) -> Callable[..., Awaitable[dict[str, Any]]]:
        if name not in TOOL_NAMES:
            raise AttributeError(name)

        async def tool(**_args: Any) -> dict[str, Any]:
            raise ToolError(f"agentring is not set up on this computer. {self.reason}")

        return tool

    def close(self) -> None:
        pass


def _guard_stdio_fd1() -> int | None:
    """Keeps native-library writes off the stdio MCP channel.

    LiveKit's FFI writes straight to fd 1 (it prints "Nvidia Decoder is supported." when it
    initializes its video decoder), and a stray line in the middle of the JSON-RPC stream is
    fatal to an MCP client. The protocol gets a duplicate of the original stdout; fd 1 is
    pointed at stderr, where the client's logs absorb the noise. Returns the fd to write the
    protocol to, or None when the descriptors are not there to redirect."""
    try:
        proto = os.dup(1)
        os.dup2(2, 1)
        return proto
    except OSError:
        return None


def run_stdio(settings: Settings | None, *, agent_name: str | None = None, device_ids: list[str] | None = None,
              not_configured: str = "") -> None:
    """`settings` None: serve with `NotConfiguredTools(not_configured)`."""
    proto = _guard_stdio_fd1()  # before anything can load the native libraries (the voice tools do)

    async def main() -> None:
        tools: Any = (AgentringTools.from_settings(settings, agent_name=agent_name, device_ids=device_ids)
                      if settings is not None else NotConfiguredTools(not_configured))

        def write(line: str) -> None:
            if proto is None:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            else:
                os.write(proto, (line + "\n").encode())

        try:
            await McpServer(tools, write).serve(lambda: asyncio.to_thread(sys.stdin.readline))
        finally:
            tools.close()

    try:
        asyncio.run(main())
    finally:
        if proto is not None:
            os.close(proto)
