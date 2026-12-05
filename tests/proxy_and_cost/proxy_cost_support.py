"""Shared, dependency-light helpers for the ``tests/proxy_and_cost`` suites.

Nothing in here is a test.  It holds three kinds of building blocks:

* **Seeding** - writes a real ``session_meta`` row and real ``agents`` rows into the SQLite schema from
  ``contracts/schema.sql`` so gate / meter / proxy code is exercised against genuine persisted state.
* **Wire fixtures** - byte-exact Anthropic / OpenAI-chat / OpenRouter SSE payloads plus an upstream
  ``httpx.MockTransport`` recorder that captures what the proxy actually put on the wire.
* **ASGI driver** - a hand-rolled ASGI caller that can *abort the client mid-stream* (``httpx.ASGITransport``
  buffers the entire response, so it can never simulate a dropped browser/agent connection).

Contract clarifications this suite pins (the frozen contract is silent on them; see each test module):

* ``token_hash`` in the ``agents`` table is ``sha256(token.encode()).hexdigest()``.
* ``ProxyGate(db)``, ``CostMeter(db)`` and ``ModelProxy(...)`` are built from the session ``Database``.
* ``UsageRecord.input_tokens`` is the *uncached* prompt tokens; ``cached_input_tokens`` (cache reads) and
  ``cache_write_tokens`` are disjoint buckets.  Total prompt size = the sum of the three.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import httpx

from board_harness.core.catalog import load_catalog
from board_harness.core.db import Database
from board_harness.core.models import SpendSummary, SpendTotals, UsageRecord

# --------------------------------------------------------------------------------------------------
# Secrets used across the suite.  They are deliberately distinctive so a substring scan is unambiguous.
# --------------------------------------------------------------------------------------------------
REAL_ANTHROPIC_KEY = "sk-ant-api03-REALANTHROPICSECRET-0123456789abcdef"
REAL_GEMINI_KEY = "AIzaSyREALGEMINISECRET-0123456789abcdefghij"
REAL_OPENROUTER_KEY = "sk-or-v1-REALOPENROUTERSECRET-0123456789abcdef0123456789"
REAL_KEYS: dict[str, str] = {
    "ANTHROPIC_API_KEY": REAL_ANTHROPIC_KEY,
    "GEMINI_API_KEY": REAL_GEMINI_KEY,
    "OPENROUTER_API_KEY": REAL_OPENROUTER_KEY,
}

UPSTREAM_ANTHROPIC = "https://api.anthropic.com/v1/messages"
UPSTREAM_GEMINI = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
UPSTREAM_OPENROUTER = "https://openrouter.ai/api/v1/chat/completions"


def hash_token(token: str) -> str:
    """The pinned token-hash scheme stored in ``agents.token_hash``."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------------------------------
# Seeding
# --------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class SeededAgent:
    name: str
    alias: str
    token: str
    provider_route: str
    model_id: str
    inference_path: str
    key_env: str
    upstream_base_url: str
    openrouter_session_uuid: str

    @property
    def proxy_prefix(self) -> str:
        return f"/proxy/{self.token}"


#: ``(agent_name, catalog_key)`` - names come from the real 49-name pool.
AGENT_LINEUP: tuple[tuple[str, str], ...] = (
    ("heron", "opus"),
    ("cedar", "gemini"),
    ("flint", "gpt-6-1"),
    ("wren", "gpt-6-2"),
)


@dataclass
class SeededSession:
    db: Database
    agents: dict[str, SeededAgent]  # keyed by catalog alias: opus / gemini / gpt-6-1 / gpt-6-2

    def __getitem__(self, alias: str) -> SeededAgent:
        return self.agents[alias]

    def set_state(self, agent: SeededAgent | str, state: str) -> None:
        name = agent if isinstance(agent, str) else agent.name
        self.db.execute("UPDATE agents SET state = ? WHERE name = ?", (state, name))

    def set_network_mode(self, mode: str) -> None:
        self.db.execute("UPDATE session_meta SET network_mode = ? WHERE id = 1", (mode,))

    def ledger_rows(self, agent: SeededAgent | str | None = None) -> list[dict[str, Any]]:
        if agent is None:
            rows = self.db.query_all("SELECT * FROM spend_ledger ORDER BY id")
        else:
            name = agent if isinstance(agent, str) else agent.name
            rows = self.db.query_all("SELECT * FROM spend_ledger WHERE agent_name = ? ORDER BY id", (name,))
        return [dict(r) for r in rows]

    def last_alerted_milestone(self) -> int:
        row = self.db.query_one("SELECT last_alerted_milestone FROM session_meta WHERE id = 1")
        assert row is not None
        return int(row["last_alerted_milestone"])


def seed_session(
    db: Database,
    *,
    network_mode: str = "open",
    spend_alert_step_usd: float = 5.0,
    initial_state: str = "working",
) -> SeededSession:
    """Insert one ``session_meta`` row and one ``agents`` row per catalog entry in :data:`AGENT_LINEUP`."""
    catalog = load_catalog()
    now = "2026-12-05T12:00:00.000Z"
    db.execute(
        "INSERT INTO session_meta (id, session_id, title, network_mode, status, spend_alert_step_usd, "
        "created_at, updated_at) VALUES (1, 'sess-test', 'proxy tests', ?, 'active', ?, ?, ?)",
        (network_mode, spend_alert_step_usd, now, now),
    )
    agents: dict[str, SeededAgent] = {}
    for name, alias in AGENT_LINEUP:
        resolved = catalog.resolve(alias)
        token = f"bhtok-{name}-{hashlib.sha1(name.encode()).hexdigest()[:12]}-{alias}"
        session_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"openrouter-session/{name}"))
        db.execute(
            "INSERT INTO agents (name, model_alias, display_name, provider_route, freehand_provider, "
            "model_id, reasoning_effort, state, token_hash, openrouter_session_uuid, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                name,
                resolved.model_alias,
                resolved.display_name,
                resolved.provider_route,
                resolved.freehand_provider,
                resolved.model_id,
                resolved.reasoning_effort,
                initial_state,
                hash_token(token),
                session_uuid,
                now,
            ),
        )
        agents[alias] = SeededAgent(
            name=name,
            alias=alias,
            token=token,
            provider_route=resolved.provider_route,
            model_id=resolved.model_id,
            inference_path=resolved.inference_path,
            key_env=resolved.key_env,
            upstream_base_url=resolved.upstream_base_url,
            openrouter_session_uuid=session_uuid,
        )
    return SeededSession(db=db, agents=agents)


def chat_body(agent: SeededAgent, **extra: Any) -> dict[str, Any]:
    """A minimal valid request body for ``agent`` (Anthropic Messages or OpenAI chat shape)."""
    body: dict[str, Any] = {
        "model": agent.model_id,
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }
    if agent.provider_route == "anthropic":
        body["max_tokens"] = 1024
    body.update(extra)
    return body


# --------------------------------------------------------------------------------------------------
# Static key vault (duck-typed: ModelProxy only ever calls ``vault.get(key_env)``)
# --------------------------------------------------------------------------------------------------
class StaticVault:
    def __init__(self, keys: dict[str, str] | None = None) -> None:
        self._keys = dict(REAL_KEYS if keys is None else keys)

    def get(self, key_name: str) -> str | None:
        return self._keys.get(key_name)

    def __repr__(self) -> str:  # never leak, even in a failing assertion diff
        return f"StaticVault(keys={sorted(self._keys)})"


# --------------------------------------------------------------------------------------------------
# Usage sink that records exactly what the forwarder parsed off the wire
# --------------------------------------------------------------------------------------------------
@dataclass
class RecordingSink:
    records: list[UsageRecord] = field(default_factory=list)

    def record_usage(self, record: UsageRecord) -> SpendSummary:
        self.records.append(record)
        return SpendSummary(
            agent_name=record.agent_name,
            agent_spend=SpendTotals(
                input_tokens=record.input_tokens,
                cached_input_tokens=record.cached_input_tokens,
                cache_write_tokens=record.cache_write_tokens,
                output_tokens=record.output_tokens,
                reasoning_tokens=record.reasoning_tokens,
            ),
            session_total_usd=0.0,
        )


# --------------------------------------------------------------------------------------------------
# SSE payload builders (byte exact; each event ends with a blank line)
# --------------------------------------------------------------------------------------------------
def sse_event(event: str | None, data: Any) -> bytes:
    payload = data if isinstance(data, str) else json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {payload}\n\n".encode()


def anthropic_stream(
    *,
    input_tokens: int = 1200,
    cache_read: int = 4500,
    cache_write: int = 300,
    output_tokens: int = 42,
    text: str = "Hello 🌍 world",
    cumulative_delta_usage: bool = False,
) -> list[bytes]:
    """Anthropic ``/v1/messages`` stream.  ``message_start.usage.output_tokens`` is the *initial* 1 and
    ``message_delta.usage.output_tokens`` is the final *cumulative* count (never to be summed)."""
    start_usage = {
        "input_tokens": input_tokens,
        "cache_creation_input_tokens": cache_write,
        "cache_read_input_tokens": cache_read,
        "output_tokens": 1,
    }
    delta_usage: dict[str, int] = {"output_tokens": output_tokens}
    if cumulative_delta_usage:
        delta_usage = {**start_usage, "output_tokens": output_tokens}
    return [
        sse_event(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_01XYZ",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": start_usage,
                },
            },
        ),
        sse_event(
            "content_block_start",
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        ),
        sse_event("ping", {"type": "ping"}),
        sse_event(
            "content_block_delta",
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        ),
        sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}),
        sse_event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": delta_usage,
            },
        ),
        sse_event("message_stop", {"type": "message_stop"}),
    ]


def chat_stream(
    *,
    model: str = "gemini-4-neon",
    prompt_tokens: int = 2000,
    completion_tokens: int = 300,
    cached_tokens: int | None = 1500,
    cache_write_tokens: int | None = None,
    reasoning_tokens: int | None = 120,
    cost: float | None = None,
    text_parts: Iterable[str] = ("Hel", "lo 🌍"),
    comment_lines: bool = False,
    done: bool = True,
) -> list[bytes]:
    """OpenAI-format chat-completions stream ending in a ``choices: []`` usage chunk and ``[DONE]``."""
    chunks: list[bytes] = []
    if comment_lines:
        chunks.append(b": OPENROUTER PROCESSING\n\n")
    for i, part in enumerate(text_parts):
        delta: dict[str, Any] = {"content": part}
        if i == 0:
            delta["role"] = "assistant"
        chunks.append(
            sse_event(
                None,
                {
                    "id": "gen-1",
                    "object": "chat.completion.chunk",
                    "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                },
            )
        )
        if comment_lines:
            chunks.append(b": OPENROUTER PROCESSING\n\n")
    chunks.append(
        sse_event(
            None,
            {
                "id": "gen-1",
                "object": "chat.completion.chunk",
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
        )
    )
    usage: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }
    prompt_details: dict[str, int] = {}
    if cached_tokens is not None:
        prompt_details["cached_tokens"] = cached_tokens
    if cache_write_tokens is not None:
        prompt_details["cache_write_tokens"] = cache_write_tokens
    if prompt_details:
        usage["prompt_tokens_details"] = prompt_details
    if reasoning_tokens is not None:
        usage["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    if cost is not None:
        usage["cost"] = cost
    chunks.append(
        sse_event(
            None,
            {
                "id": "gen-1",
                "object": "chat.completion.chunk",
                "model": model,
                "choices": [],
                "usage": usage,
            },
        )
    )
    if done:
        chunks.append(b"data: [DONE]\n\n")
    return chunks


def resplit(chunks: Iterable[bytes], size: int) -> list[bytes]:
    """Re-cut a byte stream into ``size``-byte pieces (splits JSON, UTF-8 sequences and ``\\n\\n``)."""
    blob = b"".join(chunks)
    return [blob[i : i + size] for i in range(0, len(blob), size)]


# --------------------------------------------------------------------------------------------------
# Upstream recorder
# --------------------------------------------------------------------------------------------------
@dataclass
class CapturedRequest:
    method: str
    url: httpx.URL
    headers: httpx.Headers
    body: bytes

    @property
    def json(self) -> Any:
        return json.loads(self.body)

    def everything(self) -> bytes:
        """URL + every header + body as one blob, for 'secret never forwarded' substring scans."""
        head = f"{self.method} {self.url}\n" + "\n".join(f"{k}: {v}" for k, v in self.headers.items())
        return head.encode() + b"\n\n" + self.body


Responder = Callable[[CapturedRequest], "httpx.Response | Awaitable[httpx.Response]"]


class Upstream:
    """Stand-in for api.anthropic.com / Gemini / OpenRouter behind ``httpx.MockTransport``."""

    def __init__(self, responder: Responder | None = None) -> None:
        self.requests: list[CapturedRequest] = []
        self.responder: Responder = responder or (lambda _req: httpx.Response(200, json={"ok": True}))

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        captured = CapturedRequest(request.method, request.url, request.headers, request.content)
        self.requests.append(captured)
        result = self.responder(captured)
        if asyncio.iscoroutine(result):
            result = await result
        assert isinstance(result, httpx.Response)
        return result

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self), timeout=httpx.Timeout(10.0))

    @property
    def only(self) -> CapturedRequest:
        assert len(self.requests) == 1, f"expected exactly one upstream call, saw {len(self.requests)}"
        return self.requests[0]


class ScriptedStream(httpx.AsyncByteStream):
    """An upstream response body that behaves like a provider connection.

    * ``chunks`` are yielded one at a time (with a loop yield between each, so cancellation can interleave).
    * ``then_stall`` blocks forever afterwards (a model that stops talking mid-stream);
      ``then_raise`` raises e.g. ``httpx.ReadError`` afterwards (the upstream connection dies);
      ``gate`` makes the stream wait for the event *before* the first chunk.
    * ``aclose()`` is the only thing that sets ``closed`` - exactly like a real transport it contains an
      ``await`` (releasing the socket), so an unshielded close inside a cancelled task never completes, and a
      proxy that forgets to close the response never trips it (garbage collection is *not* a close here).
    """

    def __init__(
        self,
        chunks: Iterable[bytes],
        *,
        then_stall: bool = False,
        then_raise: Exception | None = None,
        gate: asyncio.Event | None = None,
        closed: asyncio.Event | None = None,
    ) -> None:
        self._chunks = list(chunks)
        self._then_stall = then_stall
        self._then_raise = then_raise
        self._gate = gate
        self._closed = closed

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self._gate is not None:
            await self._gate.wait()
        for chunk in self._chunks:
            yield chunk
            await asyncio.sleep(0)
        if self._then_raise is not None:
            raise self._then_raise
        if self._then_stall:
            await asyncio.Event().wait()

    async def aclose(self) -> None:
        await asyncio.sleep(0)  # a real transport awaits while it releases the connection
        if self._closed is not None:
            self._closed.set()


def sse_response(
    chunks: Iterable[bytes],
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
    then_stall: bool = False,
    then_raise: Exception | None = None,
    gate: asyncio.Event | None = None,
    closed: asyncio.Event | None = None,
) -> httpx.Response:
    merged = {"content-type": "text/event-stream; charset=utf-8", "cache-control": "no-cache"}
    merged.update(headers or {})
    stream = ScriptedStream(chunks, then_stall=then_stall, then_raise=then_raise, gate=gate, closed=closed)
    return httpx.Response(status, headers=merged, stream=stream)


# --------------------------------------------------------------------------------------------------
# ASGI driver able to drop the client mid-stream
# --------------------------------------------------------------------------------------------------
@dataclass
class AsgiResult:
    status: int | None
    headers: list[tuple[bytes, bytes]]
    chunks: list[bytes]
    exception: BaseException | None

    @property
    def body(self) -> bytes:
        return b"".join(self.chunks)


async def asgi_call(
    app: Any,
    *,
    method: str = "POST",
    path: str,
    query: str = "",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    disconnect_when: Callable[[bytes], bool] | None = None,
    timeout_s: float = 5.0,
) -> AsgiResult:
    """Call ``app`` directly, optionally disconnecting once the response body satisfies ``disconnect_when``.

    Declares ASGI ``spec_version`` 2.3 so Starlette's ``StreamingResponse`` uses its ``http.disconnect``
    listener (the same code path uvicorn exercises when a real client hangs up).
    """
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    raw_headers.append((b"content-length", str(len(body)).encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": raw_headers,
        "client": ("127.0.0.1", 50505),
        "server": ("testserver", 80),
    }
    request_sent = False
    hang_up = asyncio.Event()
    chunks: list[bytes] = []
    state: dict[str, Any] = {"status": None, "headers": []}

    async def receive() -> dict[str, Any]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await hang_up.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            state["status"] = message["status"]
            state["headers"] = list(message.get("headers", []))
        elif message["type"] == "http.response.body":
            data = message.get("body", b"")
            if data:
                chunks.append(data)
            if disconnect_when is not None and disconnect_when(b"".join(chunks)):
                hang_up.set()

    exception: BaseException | None = None
    try:
        await asyncio.wait_for(app(scope, receive, send), timeout=timeout_s)
    except TimeoutError:
        raise
    except Exception as exc:
        exception = exc
    return AsgiResult(state["status"], state["headers"], chunks, exception)


# --------------------------------------------------------------------------------------------------
# Log + output harvesting for the "secrets never leak" assertions
# --------------------------------------------------------------------------------------------------
def all_log_text(records: Iterable[logging.LogRecord]) -> str:
    """Every log record rendered the way a real handler would (message **and** formatted traceback).

    The *test's own* downstream ``httpx`` client logs ``POST http://testserver/proxy/<token>/...`` at INFO;
    those lines describe the caller, not the proxy, so they are skipped.  Lines from the proxy's own upstream
    client (``https://api.anthropic.com/...``) are kept - a key smuggled into an upstream URL must be caught.
    """
    fmt = logging.Formatter("%(name)s %(levelname)s %(message)s")
    parts: list[str] = []
    for record in records:
        if record.name == "httpx" and "//testserver" in record.getMessage():
            continue
        parts.append(fmt.format(record))
        parts.append(repr(record.args))
        parts.append(str(record.msg))
    return "\n".join(parts)


# --------------------------------------------------------------------------------------------------
# Assembling gate + meter + proxy into one ASGI app (imports are lazy so that a missing Lane 2 module
# only fails the tests that need it, not collection of the unrelated key-vault suite via conftest)
# --------------------------------------------------------------------------------------------------
def agent_headers(agent: SeededAgent, **extra: str) -> dict[str, str]:
    """Headers a Freehand agent container really sends (Anthropic: placeholder ``x-api-key`` = its token)."""
    headers = {"content-type": "application/json", "accept": "text/event-stream"}
    if agent.provider_route == "anthropic":
        headers.update(
            {
                "x-api-key": agent.token,
                "anthropic-version": "2023-06-01",
                "anthropic-beta": "interleaved-thinking-2025-05-14,fine-grained-tool-streaming-2025-05-14",
            }
        )
    headers.update(extra)
    return headers


@dataclass
class ProxyStack:
    seeded: SeededSession
    upstream: Upstream
    sink: Any
    vault: Any
    gate: Any
    proxy: Any
    app: Any

    def http(self, *, raise_app_exceptions: bool = True) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=self.app, raise_app_exceptions=raise_app_exceptions)
        return httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=10.0)

    @staticmethod
    def url_for(agent: SeededAgent, *, subpath: str | None = None, token: str | None = None,
                query: str | None = None) -> tuple[str, str]:
        path = f"/proxy/{token or agent.token}{subpath if subpath is not None else agent.inference_path}"
        if query is None:
            query = "beta=true" if agent.provider_route == "anthropic" else ""
        return path, query

    async def post(
        self,
        agent: SeededAgent,
        body: dict[str, Any] | None = None,
        *,
        subpath: str | None = None,
        token: str | None = None,
        query: str | None = None,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        raise_app_exceptions: bool = True,
    ) -> httpx.Response:
        path, query = self.url_for(agent, subpath=subpath, token=token, query=query)
        payload = content if content is not None else json.dumps(chat_body(agent) if body is None else body).encode()
        url = path + (f"?{query}" if query else "")
        async with self.http(raise_app_exceptions=raise_app_exceptions) as client:
            return await asyncio.wait_for(
                client.post(url, content=payload, headers=agent_headers(agent, **(headers or {}))), timeout=10
            )

    async def abortable_post(
        self,
        agent: SeededAgent,
        body: dict[str, Any] | None = None,
        *,
        disconnect_when: Callable[[bytes], bool] | None = None,
        subpath: str | None = None,
        token: str | None = None,
        query: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> AsgiResult:
        path, query = self.url_for(agent, subpath=subpath, token=token, query=query)
        payload = json.dumps(chat_body(agent) if body is None else body).encode()
        return await asgi_call(
            self.app,
            path=path,
            query=query,
            headers=agent_headers(agent, **(headers or {})),
            body=payload,
            disconnect_when=disconnect_when,
        )


def build_proxy_stack(
    seeded: SeededSession,
    upstream: Upstream,
    *,
    vault: Any | None = None,
    sink: Any | None = None,
) -> ProxyStack:
    """Wire the *real* ``ProxyGate`` and ``ModelProxy`` to a recording usage sink and a mock upstream.

    Pinned constructor shapes (keyword-only for ``ModelProxy``)::

        gate  = ProxyGate(db)
        proxy = ModelProxy(gate=gate, vault=vault, usage_sink=sink, http_client=client, db=db)
        app.include_router(proxy.router)       # route: /proxy/{token}/{subpath:path}
    """
    from board_harness.server.proxy.forwarder import ModelProxy
    from board_harness.server.proxy.gate import ProxyGate
    from fastapi import FastAPI

    the_vault = vault if vault is not None else StaticVault()
    the_sink = sink if sink is not None else RecordingSink()
    gate = ProxyGate(seeded.db)
    proxy = ModelProxy(
        gate=gate, vault=the_vault, usage_sink=the_sink, http_client=upstream.client(), db=seeded.db
    )
    app = FastAPI()
    app.include_router(proxy.router)
    return ProxyStack(
        seeded=seeded, upstream=upstream, sink=the_sink, vault=the_vault, gate=gate, proxy=proxy, app=app
    )


def handoff_keys(path: Any, keys: dict[str, str]) -> Any:
    """Load a *real* ``KeyVault`` through its real Unix-socket hand-off (used by one integration test)."""
    import socket
    import threading
    import time

    from board_harness.server.keys.vault import KeyVault

    vault = KeyVault()
    errors: list[BaseException] = []

    def receive() -> None:
        try:
            vault.start_unix_socket_receiver(socket_path=path, required_keys=set(keys), timeout_s=8.0)
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    worker = threading.Thread(target=receive, daemon=True)
    worker.start()
    deadline = time.monotonic() + 5.0
    while True:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(str(path))
            break
        except (FileNotFoundError, ConnectionRefusedError):
            sock.close()
            if time.monotonic() > deadline:
                raise AssertionError("key vault receiver never became connectable") from None
            time.sleep(0.002)
    sock.sendall(json.dumps(keys).encode())
    sock.shutdown(socket.SHUT_WR)
    sock.settimeout(2.0)
    try:
        while sock.recv(4096):
            pass
    except OSError:
        pass
    sock.close()
    worker.join(timeout=5)
    assert not errors, errors
    return vault


# --------------------------------------------------------------------------------------------------
# Watching the filesystem for any contact with a given file name (transcript.json)
# --------------------------------------------------------------------------------------------------
class FileAccessSpy:
    """Record every ``open`` / ``os.open`` / rename / unlink / utime / truncate whose path ends in ``suffix``.

    It wraps (and still calls) the real functions, so behaviour is unchanged; it only observes.
    """

    def __init__(self, suffix: str) -> None:
        self.suffix = suffix
        self.hits: list[tuple[str, str]] = []

    def _record(self, fn_name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        candidates = list(args[:2]) + [kwargs.get("path"), kwargs.get("file"), kwargs.get("src"), kwargs.get("dst")]
        for cand in candidates:
            if isinstance(cand, (str, bytes, os.PathLike)):
                text = os.fsdecode(cand)
                if text.endswith(self.suffix):
                    self.hits.append((fn_name, text))

    def install(self, monkeypatch: Any) -> None:
        import builtins
        import io

        def wrap(module: Any, name: str) -> None:
            original = getattr(module, name)

            def spy(*args: Any, **kwargs: Any) -> Any:
                self._record(f"{module.__name__}.{name}", args, kwargs)
                return original(*args, **kwargs)

            monkeypatch.setattr(module, name, spy)

        wrap(builtins, "open")
        wrap(io, "open")
        for fn in ("open", "rename", "replace", "remove", "unlink", "utime", "truncate", "chmod"):
            wrap(os, fn)
