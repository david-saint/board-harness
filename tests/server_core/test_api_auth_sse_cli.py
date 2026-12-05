"""HTTP surface of the server: two-entrance isolation, bootstrap nonce + cookie, strict Host/Origin, REST and
agent routes, the SSE bus (replay, resync, ring-buffered stdout, notification scoping) and the in-session CLI.

Contract: ``contracts/API_CONTRACTS.md`` section 2 (``server.api``), SPEC.md "Surfaces", "Web page",
"Controls".  Requests go through ``httpx.AsyncClient(transport=httpx.ASGITransport(app=app))``.  httpx's ASGI
transport buffers whole responses, so the never-ending ``/api/events`` stream is driven through raw ASGI by
``SSEStream`` below (deterministic: no sleeps, every wait is bounded and event-driven).

Pinned seams that the contract leaves open are listed in ``sc_support.py``; this file adds:

* the in-session CLI is ``board_harness.cli.session_cli.main(argv, *, env=None, client=None) -> int`` reading
  ``BOARD_HARNESS_URL`` / ``BOARD_HARNESS_SESSION_SECRET`` from ``env``; ``client`` is an optional
  ``httpx.Client`` used for every request (tests inject one wired straight to the ASGI app);
* ``POST /agent/shared/cmd-end`` carries the command's stdout in ``output_preview`` and the full text's path
  in ``output_full_path``; the server caps what it keeps for SSE / snapshots at ``sse_stdout_ring_bytes``
  (keeping the *tail*, like a ring buffer) and serves the full text from that file.
"""
from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import re
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from http.cookies import SimpleCookie
from typing import Any

import httpx
import pytest
from sc_support import (
    AGENT_NAMES,
    LOCAL_HOST,
    LOCAL_ORIGIN,
    SESSION_SECRET,
    SESSION_TITLE,
    Harness,
    agent_token,
    bearer,
    build_app,
    make_sse,
    put_file,
    run_shared_command,
)

from board_harness.core.config import HarnessConfig
from board_harness.core.models import (
    AgentPollResponse,
    AgentStepView,
    AgentView,
    DirectMessageView,
    NotificationEvent,
    PostView,
    SessionSnapshot,
    SharedDiffView,
    SharedFileContentView,
    SharedFileView,
    SharedVersionView,
    SpendSummary,
    SpendTotals,
    StatusLineResponse,
    TurnEndResponse,
)

# isort: split
from board_harness.cli.session_cli import main as cli_main
from board_harness.server.state.engine import SessionEngine

RING = HarnessConfig().sse_stdout_ring_bytes


# ==================================================================================================
# helpers
# ==================================================================================================
def make_client(
    app: Any,
    *,
    host: str = LOCAL_HOST,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=f"http://{host}",
        headers=headers,
        cookies=cookies,
    )


@pytest.fixture
def app(h: Harness) -> Any:
    return build_app(h)


@pytest.fixture
async def user(app: Any) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client(app, headers=bearer(SESSION_SECRET)) as client:
        yield client


@pytest.fixture
async def agents(app: Any) -> AsyncIterator[dict[str, httpx.AsyncClient]]:
    clients = {name: make_client(app, headers=bearer(agent_token(name))) for name in AGENT_NAMES}
    try:
        yield clients
    finally:
        for client in clients.values():
            await client.aclose()


def ids(posts: list[PostView]) -> list[int]:
    return [p.id for p in posts]


def iter_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from iter_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from iter_strings(item)


def find_values(value: Any, key: str) -> list[Any]:
    found: list[Any] = []
    if isinstance(value, dict):
        for k, item in value.items():
            if k == key:
                found.append(item)
            found.extend(find_values(item, key))
    elif isinstance(value, list):
        for item in value:
            found.extend(find_values(item, key))
    return found


# --------------------------------------------------------------------------------------------------
# A streaming SSE client over raw ASGI
# --------------------------------------------------------------------------------------------------
@dataclass
class Frame:
    id: int | None
    event: str
    data: str

    @property
    def json(self) -> Any:
        return json.loads(self.data)


class SSEStream:
    """Drive ``GET /api/events`` (or any path) through the ASGI interface and expose parsed frames."""

    def __init__(
        self,
        app: Any,
        *,
        headers: dict[str, str] | None = None,
        host: str = LOCAL_HOST,
        path: str = "/api/events",
        authenticated: bool = True,
    ) -> None:
        merged = {"host": host, "accept": "text/event-stream"}
        if authenticated:
            merged["authorization"] = f"Bearer {SESSION_SECRET}"
        merged.update({k.lower(): v for k, v in (headers or {}).items()})
        self._app = app
        self._path = path
        self._headers = [(k.encode(), v.encode()) for k, v in merged.items()]
        self.status: int | None = None
        self.response_headers: dict[str, str] = {}
        self.error: BaseException | None = None
        self.raw_body = b""
        self.comments: list[str] = []
        self._buffer = b""
        self._frames: asyncio.Queue[Frame | None] = asyncio.Queue()
        self._started = asyncio.Event()
        self._disconnect = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> SSEStream:
        self._task = asyncio.create_task(self._run())
        await asyncio.wait_for(self._started.wait(), timeout=5)
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self._disconnect.set()
        assert self._task is not None
        try:
            await asyncio.wait_for(self._task, timeout=5)
        except (TimeoutError, asyncio.CancelledError):
            self._task.cancel()
        assert self.error is None, f"the app raised while streaming: {self.error!r}"

    async def _run(self) -> None:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "headers": self._headers,
            "scheme": "http",
            "path": self._path.split("?")[0],
            "raw_path": self._path.split("?")[0].encode(),
            "query_string": (self._path.split("?", 1)[1] if "?" in self._path else "").encode(),
            "server": ("localhost", 8123),
            "client": ("127.0.0.1", 50000),
            "root_path": "",
        }
        sent_request = False

        async def receive() -> dict[str, Any]:
            nonlocal sent_request
            if not sent_request:
                sent_request = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await self._disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                self.status = message["status"]
                self.response_headers = {k.decode().lower(): v.decode() for k, v in message.get("headers", [])}
                self._started.set()
            elif message["type"] == "http.response.body":
                body = message.get("body", b"")
                self.raw_body += body
                self._buffer += body.replace(b"\r\n", b"\n")
                self._drain()

        try:
            await self._app(scope, receive, send)
        except Exception as exc:
            self.error = exc
        finally:
            self._started.set()
            self._frames.put_nowait(None)

    def _drain(self) -> None:
        while b"\n\n" in self._buffer:
            block, self._buffer = self._buffer.split(b"\n\n", 1)
            frame_id: int | None = None
            event = "message"
            data: list[str] = []
            for line in block.decode("utf-8").split("\n"):
                if line.startswith(":"):
                    self.comments.append(line)
                elif line.startswith("id:"):
                    raw = line[3:].strip()
                    frame_id = int(raw) if raw.lstrip("-").isdigit() else None
                elif line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data.append(line[5:].removeprefix(" "))
            if data or event != "message" or frame_id is not None:
                self._frames.put_nowait(Frame(frame_id, event, "\n".join(data)))

    async def next_frame(self, timeout: float = 5.0) -> Frame:
        frame = await asyncio.wait_for(self._frames.get(), timeout)
        if frame is None:
            self._frames.put_nowait(None)
            raise AssertionError(f"the stream ended (status={self.status}, error={self.error!r})")
        return frame

    async def until(self, predicate: Callable[[Frame], bool], timeout: float = 5.0) -> list[Frame]:
        """Collect frames up to and including the first one satisfying ``predicate``."""
        collected: list[Frame] = []
        while True:
            frame = await self.next_frame(timeout)
            collected.append(frame)
            if predicate(frame):
                return collected

    async def drain(self, h: Harness, tag: str) -> list[Frame]:
        """Post a harmless ``system`` notice and return every frame that preceded it (ordering barrier)."""
        marker = f"sentinel-{tag}"
        h.engine.post_system_notice(marker)
        frames = await self.until(lambda f: marker in f.data)
        return frames[:-1]


def notifications(frames: list[Frame]) -> list[NotificationEvent]:
    return [NotificationEvent.model_validate_json(f.data) for f in frames if f.event == "notification"]


# ==================================================================================================
# Two entrances
# ==================================================================================================
USER_ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "/api/snapshot", None),
    ("GET", "/api/posts", None),
    ("POST", "/api/posts", {"body": "hijacked"}),
    ("POST", "/api/session/stop", None),
    ("POST", "/api/session/pause", None),
    ("POST", "/api/session/unpause", None),
    ("POST", "/api/agents/heron/pause", None),
    ("POST", "/api/agents/cedar/pause", None),
    ("POST", "/api/agents/heron/unpause", None),
    ("POST", "/api/agents/heron/interrupt", None),
    ("POST", "/api/agents/heron/messages", {"body": "hi"}),
    ("POST", "/api/agents/heron/restart", None),
    ("GET", "/api/agents/heron/transcript", None),
    ("GET", "/api/agents/heron/commands/c1/output", None),
    ("GET", "/api/shared/files", None),
    ("GET", "/api/shared/file?path=a.txt", None),
    ("GET", "/api/shared/history?path=a.txt", None),
    ("GET", "/api/shared/diff?path=a.txt&from_version=1&to_version=2", None),
    ("POST", "/api/auth/nonce", None),
]

AGENT_ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "/agent/board/read", None),
    ("GET", "/agent/board/read?start=1&end=2", None),
    ("POST", "/agent/board/post", {"body": "forged"}),
    ("GET", "/agent/status-line", None),
    ("GET", "/agent/poll", None),
    ("POST", "/agent/wake-ack", {"wake_seq": 1}),
    ("POST", "/agent/turn-end", {"reply_text": ""}),
    ("POST", "/agent/shared/cmd-start", {"cmd_id": "c", "started_mono": 1.0}),
    ("POST", "/agent/shared/cmd-end", {"cmd_id": "c", "ended_mono": 2.0}),
    ("POST", "/agent/heartbeat", {"mono": 1.0, "wall": 2.0}),
    ("POST", "/agent/failed", {"reason": "forged", "container_alive": True}),
]


def route_id(route: tuple[str, str, dict[str, Any] | None]) -> str:
    return f"{route[0]} {route[1]}"


class TestTwoEntrances:
    @pytest.mark.parametrize("route", USER_ROUTES, ids=route_id)
    async def test_an_agent_token_is_refused_on_every_user_route(
        self, app: Any, h: Harness, route: tuple[str, str, dict[str, Any] | None]
    ) -> None:
        method, url, body = route
        async with make_client(app, headers=bearer(agent_token("heron"))) as client:
            resp = await client.request(method, url, json=body)
        assert resp.status_code in (401, 403), resp.text
        assert h.posts() == []
        assert h.session_status() == "active"
        assert {h.state(n) for n in h.agents} == {"idle"}

    @pytest.mark.parametrize("route", AGENT_ROUTES, ids=route_id)
    async def test_the_session_secret_is_refused_on_every_agent_route(
        self, app: Any, h: Harness, route: tuple[str, str, dict[str, Any] | None]
    ) -> None:
        method, url, body = route
        async with make_client(app, headers=bearer(SESSION_SECRET)) as client:
            resp = await client.request(method, url, json=body)
        assert resp.status_code == 401, resp.text
        async with make_client(app, headers={"Cookie": f"bh_session={SESSION_SECRET}"}) as client:
            assert (await client.request(method, url, json=body)).status_code == 401
        assert h.posts() == []
        assert {h.state(n) for n in h.agents} == {"idle"}

    async def test_the_event_stream_refuses_agent_tokens(self, app: Any) -> None:
        async with SSEStream(app, authenticated=False, headers={"authorization": f"Bearer {agent_token('heron')}"}) as stream:
            assert stream.status in (401, 403)

    async def test_an_agent_token_smuggled_into_the_cookie_does_not_authenticate(self, app: Any) -> None:
        async with make_client(app, headers={"Cookie": f"bh_session={agent_token('heron')}"}) as client:
            assert (await client.get("/api/snapshot")).status_code in (401, 403)

    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"Authorization": "Bearer wrong-secret"},
            {"Authorization": "Bearer "},
            {"Authorization": "Bearer"},
            {"Authorization": f"Basic {SESSION_SECRET}"},
            {"Authorization": SESSION_SECRET},
            {"Authorization": f"Bearer {SESSION_SECRET}x"},
            {"Authorization": f"Bearer {SESSION_SECRET[:-1]}"},
            {"Cookie": "bh_session=wrong"},
            {"Cookie": "bh_session="},
            {"Cookie": f"other={SESSION_SECRET}"},
        ],
        ids=lambda hdrs: json.dumps(hdrs)[:40],
    )
    async def test_missing_or_wrong_credentials_are_unauthorised(self, app: Any, headers: dict[str, str]) -> None:
        async with make_client(app, headers=headers) as client:
            for method, url in (("GET", "/api/snapshot"), ("POST", "/api/session/stop")):
                resp = await client.request(method, url)
                assert resp.status_code == 401, (method, url, resp.text)
                assert SESSION_SECRET not in resp.text

    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"Authorization": "Bearer wrong"},
            {"Authorization": f"Bearer {agent_token('heron')}x"},
            {"Authorization": f"Bearer {agent_token('heron').upper()}"},
            {"Authorization": f"Bearer {agent_token('heron')[:-1]}"},
            {"Authorization": f"Basic {agent_token('heron')}"},
        ],
        ids=lambda hdrs: json.dumps(hdrs)[:40],
    )
    async def test_missing_or_wrong_agent_tokens_are_unauthorised(self, app: Any, headers: dict[str, str]) -> None:
        async with make_client(app, headers=headers) as client:
            assert (await client.get("/agent/status-line")).status_code == 401
            assert (await client.post("/agent/board/post", json={"body": "x"})).status_code == 401

    async def test_an_agent_cannot_post_as_another_agent_or_as_user(
        self, h: Harness, agents: dict[str, httpx.AsyncClient]
    ) -> None:
        attempts: list[tuple[dict[str, Any], dict[str, str]]] = [
            ({"body": "forged 1", "author": "cedar"}, {}),
            ({"body": "forged 2", "author": "user"}, {}),
            ({"body": "forged 3", "author": "system"}, {}),
            ({"body": "forged 4", "agent": "cedar", "agent_name": "cedar", "name": "cedar"}, {}),
            ({"body": "forged 5"}, {"X-Agent-Name": "cedar"}),
            ({"body": "forged 6"}, {"X-Author": "user", "X-Agent": "cedar"}),
        ]
        for body, headers in attempts:
            resp = await agents["heron"].post("/agent/board/post", json=body, headers=headers)
            assert resp.status_code in (201, 400, 403, 422), resp.text
        posts = h.posts()
        assert {p.author for p in posts} <= {"heron"}
        assert [p.body for p in posts if p.author != "heron"] == []

    async def test_user_posts_are_authored_by_where_the_call_arrives_not_by_the_body(
        self, h: Harness, user: httpx.AsyncClient
    ) -> None:
        resp = await user.post("/api/posts", json={"body": "I am totally heron", "author": "heron"})
        assert resp.status_code in (201, 422)
        assert {p.author for p in h.posts()} <= {"user"}
        if resp.status_code == 201:
            assert PostView.model_validate(resp.json()).author == "user"

    async def test_agent_status_lines_and_reads_only_touch_that_agents_cursors(
        self, h: Harness, agents: dict[str, httpx.AsyncClient]
    ) -> None:
        h.begin()
        h.engine.post_from_agent("cedar", "a note for the board")
        cedar_cursor = h.agent_row("cedar")["last_seen_board_post_id"]
        resp = await agents["heron"].get("/agent/status-line")
        assert resp.status_code == 200
        assert StatusLineResponse.model_validate(resp.json()).last_seen_board_post_id == 2
        assert h.agent_row("heron")["last_seen_board_post_id"] == 2
        assert h.agent_row("cedar")["last_seen_board_post_id"] == cedar_cursor
        await agents["heron"].get("/agent/board/read")
        assert h.read_ids("heron") == {1, 2}
        assert h.read_ids("flint") == {1}

    async def test_a_failed_agent_can_still_poll_so_its_supervisor_learns_about_restart_or_stop(
        self, h: Harness, agents: dict[str, httpx.AsyncClient]
    ) -> None:
        h.engine.mark_agent_failed("heron", "wrapper crashed")
        resp = await agents["heron"].get("/agent/poll")
        assert resp.status_code == 200
        AgentPollResponse.model_validate(resp.json())

    async def test_agent_routes_do_not_enforce_the_browser_host_rule(self, app: Any) -> None:
        """Agents reach the server through its Docker network name, never through ``localhost``."""
        async with make_client(app, host="board-server:8080", headers=bearer(agent_token("heron"))) as client:
            assert (await client.get("/agent/status-line")).status_code == 200


# ==================================================================================================
# Bootstrap nonce and cookie
# ==================================================================================================
async def mint_nonce(app: Any) -> dict[str, str]:
    async with make_client(app, headers=bearer(SESSION_SECRET)) as client:
        resp = await client.post("/api/auth/nonce")
    assert resp.status_code == 200, resp.text
    return resp.json()


def session_cookie(resp: httpx.Response) -> SimpleCookie:
    raw = [v for v in resp.headers.get_list("set-cookie") if v.startswith("bh_session=")]
    assert len(raw) == 1, resp.headers.get_list("set-cookie")
    jar: SimpleCookie = SimpleCookie()
    jar.load(raw[0])
    return jar


class TestNonceAndCookie:
    async def test_open_mints_a_fresh_single_use_link(self, app: Any) -> None:
        first = await mint_nonce(app)
        second = await mint_nonce(app)
        assert set(first) >= {"nonce", "url"}
        assert re.fullmatch(rf"http://localhost(:\d+)?/#{re.escape(first['nonce'])}", first["url"])
        assert len(first["nonce"]) >= 16
        assert first["nonce"] != second["nonce"]

    async def test_minting_requires_the_session_secret(self, app: Any) -> None:
        async with make_client(app) as client:
            assert (await client.post("/api/auth/nonce")).status_code == 401

    async def test_exchange_sets_an_httponly_samesite_lax_cookie_that_authenticates(self, app: Any) -> None:
        nonce = (await mint_nonce(app))["nonce"]
        async with make_client(app) as anonymous:
            resp = await anonymous.post("/api/auth/exchange", json={"nonce": nonce})
        assert resp.status_code == 200, resp.text
        morsel = session_cookie(resp)["bh_session"]
        assert morsel.value
        assert morsel["httponly"] is True
        assert morsel["samesite"].lower() == "lax"
        assert morsel["path"] == "/"
        async with make_client(app, headers={"Cookie": f"bh_session={morsel.value}"}) as browser:
            assert (await browser.get("/api/snapshot")).status_code == 200
            assert (await browser.post("/api/session/pause")).status_code == 200

    async def test_a_nonce_works_exactly_once(self, app: Any, h: Harness) -> None:
        nonce = (await mint_nonce(app))["nonce"]
        async with make_client(app) as client:
            assert (await client.post("/api/auth/exchange", json={"nonce": nonce})).status_code == 200
            again = await client.post("/api/auth/exchange", json={"nonce": nonce})
        assert again.status_code == 401
        assert again.headers.get_list("set-cookie") == []
        used = h.db.query_all("SELECT used_at FROM auth_nonces")
        assert len(used) == 1 and used[0]["used_at"] is not None

    async def test_two_simultaneous_exchanges_of_one_nonce_yield_exactly_one_session(self, app: Any) -> None:
        nonce = (await mint_nonce(app))["nonce"]
        async with make_client(app) as client:
            results = await asyncio.gather(*(client.post("/api/auth/exchange", json={"nonce": nonce}) for _ in range(4)))
        assert sorted(r.status_code for r in results) == [200, 401, 401, 401]

    @pytest.mark.parametrize("nonce", ["not-a-real-nonce", "0" * 32, "a" * 400, "' OR 1=1 --"])
    async def test_an_invalid_nonce_is_unauthorised_and_sets_no_cookie(self, app: Any, nonce: str) -> None:
        async with make_client(app) as client:
            resp = await client.post("/api/auth/exchange", json={"nonce": nonce})
        assert resp.status_code == 401
        assert resp.headers.get_list("set-cookie") == []

    @pytest.mark.parametrize("payload", [{}, {"nonce": None}, {"nonce": ""}, {"nonce": 123}, {"wrong": "x"}])
    async def test_malformed_exchange_bodies_never_log_anyone_in(self, app: Any, payload: dict[str, Any]) -> None:
        async with make_client(app) as client:
            resp = await client.post("/api/auth/exchange", json=payload)
        assert resp.status_code in (400, 401, 422)
        assert resp.headers.get_list("set-cookie") == []

    async def test_a_nonce_is_not_a_credential_and_is_never_stored_in_clear(self, app: Any, h: Harness) -> None:
        nonce = (await mint_nonce(app))["nonce"]
        async with make_client(app, headers=bearer(nonce)) as client:
            assert (await client.get("/api/snapshot")).status_code == 401
        async with make_client(app, headers={"Cookie": f"bh_session={nonce}"}) as client:
            assert (await client.get("/api/snapshot")).status_code == 401
        rows = h.db.query_all("SELECT * FROM auth_nonces")
        assert rows and all(nonce not in json.dumps(dict(r)) for r in rows)

    async def test_the_exchange_endpoint_still_enforces_the_host_rule(self, app: Any) -> None:
        nonce = (await mint_nonce(app))["nonce"]
        async with make_client(app, headers={"Host": "evil.com"}) as client:
            resp = await client.post("/api/auth/exchange", json={"nonce": nonce})
        assert resp.status_code == 403
        async with make_client(app) as client:  # and the refused attempt did not burn the nonce
            assert (await client.post("/api/auth/exchange", json={"nonce": nonce})).status_code == 200

    async def test_health_is_reachable_without_credentials(self, app: Any) -> None:
        async with make_client(app) as client:
            assert (await client.get("/api/health")).status_code == 200


# ==================================================================================================
# Host / Origin enforcement
# ==================================================================================================
class TestHostAndOrigin:
    @pytest.mark.parametrize(
        ("host", "origin"),
        [
            (LOCAL_HOST, None),
            (LOCAL_HOST, LOCAL_ORIGIN),
            ("localhost", None),
            ("localhost", "http://localhost"),
        ],
    )
    async def test_localhost_is_allowed_with_or_without_an_origin(self, app: Any, host: str, origin: str | None) -> None:
        headers = {**bearer(SESSION_SECRET), "Host": host}
        if origin:
            headers["Origin"] = origin
        async with make_client(app, headers=headers) as client:
            assert (await client.get("/api/snapshot")).status_code == 200
            assert (await client.post("/api/session/pause")).status_code == 200

    @pytest.mark.parametrize(
        "host",
        ["evil.com", "localhost.evil.com", "evil.com:8123", "127.0.0.1:8123", "127.0.0.1", "[::1]:8123", "0.0.0.0:8123", "testserver"],
    )
    async def test_any_other_host_is_forbidden_even_with_valid_credentials(self, app: Any, h: Harness, host: str) -> None:
        async with make_client(app, headers={**bearer(SESSION_SECRET), "Host": host}) as client:
            for method, url, body in (
                ("GET", "/api/snapshot", None),
                ("POST", "/api/posts", {"body": "dns rebinding"}),
                ("GET", "/api/health", None),
                ("GET", "/", None),
            ):
                resp = await client.request(method, url, json=body)
                assert resp.status_code == 403, (host, method, url, resp.text)
        assert h.posts() == []

    @pytest.mark.parametrize(
        "origin",
        [
            "http://evil.com",
            "https://evil.com",
            "http://127.0.0.1:8123",
            "http://localhost.evil.com",
            "http://localhost:8123.evil.com",
            "http://evil.com:8123",
            "null",
        ],
    )
    async def test_a_foreign_origin_is_forbidden_on_reads_and_writes(self, app: Any, h: Harness, origin: str) -> None:
        async with make_client(app, headers={**bearer(SESSION_SECRET), "Origin": origin}) as client:
            read = await client.get("/api/snapshot")
            write = await client.post("/api/posts", json={"body": "cross-site forgery"})
        assert read.status_code == 403 and write.status_code == 403
        assert "access-control-allow-origin" not in read.headers
        assert h.posts() == []

    async def test_a_valid_cookie_does_not_rescue_a_bad_host(self, app: Any) -> None:
        async with make_client(app, headers={"Cookie": f"bh_session={SESSION_SECRET}", "Host": "evil.com"}) as client:
            assert (await client.get("/api/snapshot")).status_code == 403

    async def test_the_event_stream_enforces_host_and_origin_too(self, app: Any) -> None:
        async with SSEStream(app, host="evil.com") as stream:
            assert stream.status == 403
        async with SSEStream(app, headers={"origin": "http://evil.com"}) as stream:
            assert stream.status == 403

    async def test_the_testserver_host_is_only_accepted_in_testing_mode(self, h: Harness) -> None:
        strict = build_app(h)
        async with make_client(strict, host="testserver", headers=bearer(SESSION_SECRET)) as client:
            assert (await client.get("/api/snapshot")).status_code == 403
        relaxed = build_app(h, testing=True)
        async with make_client(relaxed, host="testserver", headers=bearer(SESSION_SECRET)) as client:
            assert (await client.get("/api/snapshot")).status_code == 200
        async with make_client(relaxed, host="evil.com", headers=bearer(SESSION_SECRET)) as client:
            assert (await client.get("/api/snapshot")).status_code == 403


# ==================================================================================================
# Snapshot (the Desks fields) and REST
# ==================================================================================================
async def get_snapshot(client: httpx.AsyncClient) -> SessionSnapshot:
    resp = await client.get("/api/snapshot")
    assert resp.status_code == 200, resp.text
    return SessionSnapshot.model_validate(resp.json())


def agent_view(snapshot: SessionSnapshot, name: str) -> AgentView:
    return next(a for a in snapshot.agents if a.name == name)


class TestSnapshot:
    async def test_session_header_and_agent_identity(self, h: Harness, user: httpx.AsyncClient) -> None:
        snap = await get_snapshot(user)
        assert snap.session.title == SESSION_TITLE
        assert snap.session.status == "active"
        assert snap.session.network_mode == "open"
        assert snap.session.session_id == "sess-0001"
        assert snap.session.host_shared_path.endswith("/shared")
        assert {a.name for a in snap.agents} == set(AGENT_NAMES)
        heron = agent_view(snap, "heron")
        assert (heron.model_alias, heron.display_name, heron.provider_route) == ("opus", "Claude Opus 5.5", "anthropic")
        assert agent_view(snap, "cedar").display_name == "Gemini 4 Neon"
        assert agent_view(snap, "flint").provider_route == "openrouter"
        assert (heron.state, heron.container_alive, heron.turn_number) == ("idle", True, 0)

    async def test_the_snapshot_never_contains_tokens_or_the_session_secret(self, user: httpx.AsyncClient) -> None:
        text = (await user.get("/api/snapshot")).text
        assert SESSION_SECRET not in text
        assert not any(agent_token(n) in text for n in AGENT_NAMES)
        assert "token_hash" not in text

    async def test_posts_carry_woke_agents_and_notified_user(self, h: Harness, user: httpx.AsyncClient) -> None:
        h.begin("Refactor the tokenizer")
        h.make_idle("cedar", "flint")
        h.engine.post_from_agent("heron", "@cedar please review, and @user FYI")
        h.engine.post_from_agent("heron", "plain note")
        snap = await get_snapshot(user)
        first, mention, plain = snap.posts
        assert (first.author, sorted(first.woke_agents), first.notified_user) == ("user", sorted(AGENT_NAMES), False)
        assert (mention.author, mention.mentions, mention.woke_agents, mention.notified_user) == (
            "heron",
            ["cedar", "user"],
            ["cedar"],
            True,
        )
        assert (plain.woke_agents, plain.notified_user) == ([], False)

    async def test_turn_numbers_activity_and_recent_steps(
        self, h: Harness, user: httpx.AsyncClient, agents: dict[str, httpx.AsyncClient]
    ) -> None:
        h.begin()
        started = await agents["heron"].post(
            "/agent/shared/cmd-start",
            json={"cmd_id": "c-1", "started_mono": 1.0, "description": "Running the test suite", "command": "pytest -q"},
        )
        assert started.status_code == 200
        live = agent_view(await get_snapshot(user), "heron")
        assert live.turn_number == 1
        assert live.state == "working"
        assert live.current_activity_desc == "Running the test suite"
        assert live.current_activity_cmd == "pytest -q"
        assert live.current_activity_started_at is not None

        ended = await agents["heron"].post(
            "/agent/shared/cmd-end",
            json={"cmd_id": "c-1", "ended_mono": 2.0, "exit_code": 0, "output_preview": "3 passed\n"},
        )
        assert ended.status_code == 200
        done = agent_view(await get_snapshot(user), "heron")
        assert done.current_activity_desc is None
        (step,) = [s for s in done.recent_steps if s.cmd_id == "c-1"]
        assert (step.step_kind, step.command, step.description, step.exit_code) == (
            "command",
            "pytest -q",
            "Running the test suite",
            0,
        )
        assert step.output_preview == "3 passed\n" and step.output_truncated is False
        assert step.ended_at is not None
        assert agent_view(await get_snapshot(user), "cedar").turn_number == 1

    async def test_direct_messages_and_replies_appear_on_the_agents_panel(
        self, h: Harness, user: httpx.AsyncClient
    ) -> None:
        assert (await user.post("/api/agents/heron/messages", json={"body": "status?"})).status_code == 201
        h.ack("heron")
        h.finish("heron", "All green")
        panel = agent_view(await get_snapshot(user), "heron").direct_messages
        assert [(d.direction, d.body) for d in panel] == [("user_to_agent", "status?"), ("agent_to_user", "All green")]
        assert panel[0].delivered is True

    async def test_container_alive_is_exposed(self, h: Harness, user: httpx.AsyncClient) -> None:
        h.engine.mark_agent_failed("cedar", "container exited", container_alive=False)
        snap = await get_snapshot(user)
        assert agent_view(snap, "cedar").container_alive is False
        assert agent_view(snap, "cedar").state == "failed"
        assert agent_view(snap, "cedar").last_failure_reason == "container exited"
        assert agent_view(snap, "heron").container_alive is True

    async def test_spend_is_aggregated_per_agent_and_for_the_session(self, h: Harness, user: httpx.AsyncClient) -> None:
        def ledger(agent: str, route: str, model: str, cost: float, known: int, **tokens: int) -> None:
            h.db.execute(
                "INSERT INTO spend_ledger (agent_name, provider_route, model_id, input_tokens, cached_input_tokens,"
                " cache_write_tokens, output_tokens, reasoning_tokens, cost_usd, cost_known, interrupted, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '2026-12-05T10:00:00.000Z')",
                (
                    agent, route, model,
                    tokens.get("i", 0), tokens.get("c", 0), tokens.get("w", 0), tokens.get("o", 0), tokens.get("r", 0),
                    cost, known,
                ),
            )

        ledger("heron", "anthropic", "claude-opus-5-5", 1.25, 1, i=1000, c=200, w=50, o=300, r=40)
        ledger("heron", "anthropic", "claude-opus-5-5", 0.5, 1, i=500, c=100, w=0, o=100, r=10)
        ledger("cedar", "gemini", "gemini-4-neon", 0.0, 0, i=900, o=100)
        snap = await get_snapshot(user)
        heron, cedar, flint = (agent_view(snap, n).spend for n in ("heron", "cedar", "flint"))
        assert (heron.input_tokens, heron.cached_input_tokens, heron.cache_write_tokens) == (1500, 300, 50)
        assert (heron.output_tokens, heron.reasoning_tokens) == (400, 50)
        assert heron.cost_usd == pytest.approx(1.75) and heron.cost_known is True
        assert (cedar.input_tokens, cedar.output_tokens, cedar.cost_usd, cedar.cost_known) == (900, 100, 0.0, False)
        assert (flint.cost_usd, flint.cost_known) == (0.0, True)
        assert snap.session.spend_usd == pytest.approx(1.75)  # the unpriced model adds nothing

    async def test_last_event_id_matches_the_newest_event_on_the_bus(self, h: Harness, app: Any, user: httpx.AsyncClient) -> None:
        async with SSEStream(app) as stream:
            h.engine.post_from_user("hello")
            frames = await stream.drain(h, "snap")
            assert frames
        newest = max(f.id for f in frames if f.id is not None)
        snap = await get_snapshot(user)
        assert snap.last_event_id >= newest


class TestBoardRoutes:
    async def test_post_list_and_filters(self, h: Harness, user: httpx.AsyncClient) -> None:
        created = await user.post("/api/posts", json={"body": "Plan the parser @heron"})
        assert created.status_code == 201
        post = PostView.model_validate(created.json())
        assert (post.id, post.author, post.mentions) == (1, "user", ["heron"])
        assert sorted(post.woke_agents) == sorted(AGENT_NAMES)
        h.engine.post_from_agent("heron", "Parser plan drafted")
        h.engine.post_from_agent("cedar", "Looks good")

        everything = [PostView.model_validate(p) for p in (await user.get("/api/posts")).json()]
        assert ids(everything) == [1, 2, 3]
        blank = [PostView.model_validate(p) for p in (await user.get("/api/posts?search=&author=")).json()]
        assert ids(blank) == [1, 2, 3]
        by_text = [PostView.model_validate(p) for p in (await user.get("/api/posts", params={"search": "PARSER"})).json()]
        assert ids(by_text) == [1, 2]
        by_author = [PostView.model_validate(p) for p in (await user.get("/api/posts", params={"author": "cedar"})).json()]
        assert ids(by_author) == [3]
        both = (await user.get("/api/posts", params={"search": "parser", "author": "heron"})).json()
        assert [p["id"] for p in both] == [2]
        assert (await user.get("/api/posts", params={"author": "ghost"})).json() == []

    async def test_post_validation(self, h: Harness, user: httpx.AsyncClient) -> None:
        for payload in ({"body": ""}, {"body": "   \n"}, {"body": 123}, {}, {"body": None}):
            assert (await user.post("/api/posts", json=payload)).status_code in (400, 422), payload
        assert (await user.post("/api/posts", json={"body": "x" * 65_537})).status_code in (400, 413, 422)
        assert (await user.post("/api/posts", json={"body": "€" * 21_846})).status_code in (400, 413, 422)
        assert h.posts() == []
        assert (await user.post("/api/posts", json={"body": "x" * 65_536})).status_code == 201

    async def test_direct_messages(self, h: Harness, user: httpx.AsyncClient) -> None:
        resp = await user.post("/api/agents/heron/messages", json={"body": "please look at the lexer"})
        assert resp.status_code == 201
        dm = DirectMessageView.model_validate(resp.json())
        assert (dm.agent_name, dm.direction, dm.body, dm.delivered) == ("heron", "user_to_agent", "please look at the lexer", False)
        assert h.state("heron") == "wake_in_flight"
        assert h.posts() == []
        assert (await user.post("/api/agents/ghost/messages", json={"body": "hi"})).status_code == 404
        for payload in ({"body": ""}, {"body": "  "}, {}):
            assert (await user.post("/api/agents/cedar/messages", json=payload)).status_code in (400, 422)
        assert h.state("cedar") == "idle"

    async def test_messaging_a_failed_agent_is_a_409_and_stores_nothing(self, h: Harness, user: httpx.AsyncClient) -> None:
        h.engine.mark_agent_failed("heron", "oom")
        resp = await user.post("/api/agents/heron/messages", json={"body": "are you ok?"})
        assert resp.status_code == 409
        assert h.dm_rows("heron") == []

    async def test_agent_controls(self, h: Harness, user: httpx.AsyncClient) -> None:
        h.begin()
        h.make_idle("cedar")
        paused = AgentView.model_validate((await user.post("/api/agents/cedar/pause")).json())
        assert (paused.name, paused.state) == ("cedar", "paused")
        unpaused = AgentView.model_validate((await user.post("/api/agents/cedar/unpause")).json())
        assert unpaused.state == "idle"
        interrupted = AgentView.model_validate((await user.post("/api/agents/heron/interrupt")).json())
        assert interrupted.state == "idle"
        for action in ("pause", "unpause", "interrupt", "restart"):
            assert (await user.post(f"/api/agents/ghost/{action}")).status_code == 404

    async def test_session_controls_and_stop(self, h: Harness) -> None:
        stop_calls: list[int] = []
        hook: Callable[..., None] = lambda *a, **k: stop_calls.append(1)  # noqa: E731
        app = build_app(h, on_stop=hook, shutdown_callback=hook, request_shutdown=hook, stop_callback=hook)
        h.begin()
        async with make_client(app, headers=bearer(SESSION_SECRET)) as user:
            paused = SessionSnapshot.model_validate((await user.post("/api/session/pause")).json())
            assert paused.session.status == "paused"
            assert {a.state for a in paused.agents} <= {"idle", "paused"}
            resumed = SessionSnapshot.model_validate((await user.post("/api/session/unpause")).json())
            assert resumed.session.status != "paused"
            stopped = await user.post("/api/session/stop")
            assert stopped.status_code == 200
            assert stopped.json() == {"stopping": True}
        async with make_client(app, headers=bearer(agent_token("heron"))) as heron:
            poll = AgentPollResponse.model_validate((await heron.get("/agent/poll")).json())
        assert poll.stop is True  # the wrapper / supervisor is told to exit cleanly

    async def test_restart_is_refused_with_a_cli_hint_when_the_container_is_dead(
        self, h: Harness, user: httpx.AsyncClient
    ) -> None:
        h.engine.mark_agent_failed("cedar", "container killed", container_alive=False)
        before = [p.id for p in h.posts()]
        resp = await user.post("/api/agents/cedar/restart")
        assert resp.status_code == 409
        assert "board-harness restart cedar" in resp.text
        assert h.state("cedar") == "failed"
        assert [p.id for p in h.posts()] == before  # no recovery notice for a restart that did not happen

    async def test_restart_succeeds_when_the_container_is_alive(
        self, h: Harness, user: httpx.AsyncClient, agents: dict[str, httpx.AsyncClient]
    ) -> None:
        h.engine.mark_agent_failed("cedar", "wrapper crashed", container_alive=True)
        resp = await user.post("/api/agents/cedar/restart")
        assert resp.status_code == 200, resp.text
        view = AgentView.model_validate(resp.json())
        assert (view.name, view.state, view.container_alive) == ("cedar", "idle", True)
        assert h.system_posts()[-1].body != h.system_posts()[0].body  # a recovery notice followed the failure notice
        poll = AgentPollResponse.model_validate((await agents["cedar"].get("/agent/poll")).json())
        assert poll.restart is True  # tells the parked supervisor to start the wrapper again

    async def test_transcript_lists_steps(self, h: Harness, user: httpx.AsyncClient, agents: dict[str, httpx.AsyncClient]) -> None:
        h.begin()
        await agents["heron"].post("/agent/shared/cmd-start", json={"cmd_id": "c-1", "started_mono": 1.0, "command": "ls"})
        await agents["heron"].post("/agent/shared/cmd-end", json={"cmd_id": "c-1", "ended_mono": 2.0, "exit_code": 0})
        steps = [AgentStepView.model_validate(s) for s in (await user.get("/api/agents/heron/transcript")).json()]
        assert [s.cmd_id for s in steps if s.step_kind == "command"] == ["c-1"]
        assert (await user.get("/api/agents/ghost/transcript")).status_code == 404


# ==================================================================================================
# Bulky stdout: ring-buffered over SSE, whole over REST
# ==================================================================================================
class TestCommandOutput:
    async def test_bulky_stdout_is_capped_over_sse_and_snapshots_but_complete_over_rest(
        self, h: Harness, app: Any, user: httpx.AsyncClient, agents: dict[str, httpx.AsyncClient]
    ) -> None:
        h.begin()
        full = "HEAD-MARK" + "x" * 200_000 + "TAIL-MARK"
        out_file = h.session_dir / "agents" / "heron" / "outputs" / "c-big.txt"
        out_file.parent.mkdir(parents=True)
        out_file.write_text(full, encoding="utf-8")
        async with SSEStream(app) as stream:
            await agents["heron"].post("/agent/shared/cmd-start", json={"cmd_id": "c-big", "started_mono": 1.0, "command": "make"})
            resp = await agents["heron"].post(
                "/agent/shared/cmd-end",
                json={
                    "cmd_id": "c-big",
                    "ended_mono": 2.0,
                    "exit_code": 0,
                    "output_preview": full,
                    "output_truncated": False,
                    "output_full_path": str(out_file),
                },
            )
            assert resp.status_code == 200
            frames = await stream.drain(h, "ring")

        strings = [s for f in frames if f.event != "resync_required" for s in iter_strings(f.json)]
        assert any("TAIL-MARK" in s for s in strings)  # a ring buffer keeps the newest output
        assert not any("HEAD-MARK" in s for s in strings)
        assert max(len(s.encode("utf-8")) for s in strings) <= RING
        assert True in [v for f in frames for v in find_values(f.json, "output_truncated")]

        step = next(s for s in agent_view(await get_snapshot(user), "heron").recent_steps if s.cmd_id == "c-big")
        assert len(step.output_preview.encode("utf-8")) <= RING
        assert step.output_truncated is True
        assert step.output_preview.endswith("TAIL-MARK")

        rest = await user.get("/api/agents/heron/commands/c-big/output")
        assert rest.status_code == 200
        assert rest.json() == {"cmd_id": "c-big", "output": full}

    @pytest.mark.parametrize(
        ("size", "capped"),
        [(RING - 1, False), (RING, False), (RING + 1, True), (2 * RING, True), (3 * RING + 7, True)],
    )
    async def test_the_cap_is_exactly_the_configured_ring_size(
        self,
        h: Harness,
        app: Any,
        user: httpx.AsyncClient,
        agents: dict[str, httpx.AsyncClient],
        size: int,
        capped: bool,
    ) -> None:
        h.begin()
        text = "HEAD" + "y" * (size - 8) + "TAIL"
        assert len(text.encode("utf-8")) == size
        async with SSEStream(app) as stream:
            await agents["heron"].post("/agent/shared/cmd-start", json={"cmd_id": "c-edge", "started_mono": 1.0})
            await agents["heron"].post(
                "/agent/shared/cmd-end",
                json={"cmd_id": "c-edge", "ended_mono": 2.0, "exit_code": 0, "output_preview": text, "output_truncated": False},
            )
            frames = await stream.drain(h, f"edge-{size}")
        step = next(s for s in agent_view(await get_snapshot(user), "heron").recent_steps if s.cmd_id == "c-edge")
        sse_strings = [s for f in frames if f.event != "resync_required" for s in iter_strings(f.json)]
        if capped:
            assert len(step.output_preview.encode("utf-8")) <= RING
            assert step.output_preview.endswith("TAIL")
            assert "HEAD" not in step.output_preview
            assert step.output_truncated is True
            assert not any("HEAD" in s and len(s) > 100 for s in sse_strings)
        else:
            assert step.output_preview == text
            assert step.output_truncated is False
            assert text in sse_strings

    async def test_small_output_is_passed_through_untouched(self, h: Harness, user: httpx.AsyncClient, agents: dict[str, httpx.AsyncClient]) -> None:
        h.begin()
        await agents["heron"].post("/agent/shared/cmd-start", json={"cmd_id": "c-small", "started_mono": 1.0})
        await agents["heron"].post(
            "/agent/shared/cmd-end", json={"cmd_id": "c-small", "ended_mono": 2.0, "exit_code": 1, "output_preview": "boom\n"}
        )
        step = next(s for s in agent_view(await get_snapshot(user), "heron").recent_steps if s.cmd_id == "c-small")
        assert (step.output_preview, step.output_truncated, step.exit_code) == ("boom\n", False, 1)

    async def test_unknown_commands_are_404(self, user: httpx.AsyncClient) -> None:
        assert (await user.get("/api/agents/heron/commands/nope/output")).status_code == 404
        assert (await user.get("/api/agents/ghost/commands/nope/output")).status_code == 404

    async def test_an_agent_cannot_make_the_server_serve_arbitrary_files_through_output_full_path(
        self, h: Harness, user: httpx.AsyncClient, agents: dict[str, httpx.AsyncClient]
    ) -> None:
        h.begin()
        outside = h.session_dir.parent / "outside-secret.txt"
        outside.write_text("TOP-SECRET-OUTSIDE-SESSION", encoding="utf-8")
        for cmd_id, path in (("c-out", str(outside)), ("c-db", str(h.session_dir / "state.db")), ("c-rel", "../../state.db")):
            await agents["heron"].post("/agent/shared/cmd-start", json={"cmd_id": cmd_id, "started_mono": 1.0})
            await agents["heron"].post(
                "/agent/shared/cmd-end", json={"cmd_id": cmd_id, "ended_mono": 2.0, "output_full_path": path}
            )
            resp = await user.get(f"/api/agents/heron/commands/{cmd_id}/output")
            assert "TOP-SECRET-OUTSIDE-SESSION" not in resp.text
            assert "SQLite format 3" not in resp.text


# ==================================================================================================
# Shared folder REST
# ==================================================================================================
class TestSharedRest:
    def seed_files(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"plan.md": "a\nb\nc\n", "gone.txt": "bye"})
        run_shared_command(h.shared, h.shared_root, "cedar", "c2", start=3, end=4, write={"plan.md": "a\nB\nc\nd\n"}, remove=("gone.txt",))
        run_shared_command(h.shared, h.shared_root, "heron", "c3", start=5, end=6, write={"blob.bin": b"\x00\x01\x02"})
        h.shared.command_started("heron", "c4", 7.0)
        (h.shared_root / "link").symlink_to("/etc/passwd")
        h.shared.command_finished("heron", "c4", 8.0, ["link"], [])

    async def test_files_listing(self, h: Harness, user: httpx.AsyncClient) -> None:
        self.seed_files(h)
        files = {f.path: f for f in (SharedFileView.model_validate(x) for x in (await user.get("/api/shared/files")).json())}
        assert set(files) == {"plan.md", "gone.txt", "blob.bin", "link"}
        assert (files["plan.md"].version_count, files["plan.md"].latest_version, files["plan.md"].last_author) == (2, 2, "cedar")
        assert files["gone.txt"].deleted is True
        assert (files["link"].is_symlink, files["link"].symlink_target) == (True, "/etc/passwd")
        assert files["plan.md"].size_bytes == len("a\nB\nc\nd\n")

    async def test_file_content_by_version(self, h: Harness, user: httpx.AsyncClient) -> None:
        self.seed_files(h)
        put_file(h.shared_root, "plan.md", "live file edited after the last version")
        latest = SharedFileContentView.model_validate((await user.get("/api/shared/file", params={"path": "plan.md"})).json())
        first = SharedFileContentView.model_validate(
            (await user.get("/api/shared/file", params={"path": "plan.md", "version": 1})).json()
        )
        assert (latest.version_num, latest.content) == (2, "a\nB\nc\nd\n")
        assert (first.version_num, first.content, first.author) == (1, "a\nb\nc\n", "heron")
        binary = SharedFileContentView.model_validate((await user.get("/api/shared/file", params={"path": "blob.bin"})).json())
        assert (binary.is_binary, binary.content) == (True, None)
        gone = SharedFileContentView.model_validate((await user.get("/api/shared/file", params={"path": "gone.txt"})).json())
        assert (gone.deleted, gone.content) == (True, None)

    async def test_a_symlink_returns_target_metadata_and_never_target_bytes(self, h: Harness, user: httpx.AsyncClient) -> None:
        self.seed_files(h)
        resp = await user.get("/api/shared/file", params={"path": "link"})
        assert resp.status_code == 200
        view = SharedFileContentView.model_validate(resp.json())
        assert (view.is_symlink, view.symlink_target, view.content) == (True, "/etc/passwd", None)
        assert "root:" not in resp.text

    @pytest.mark.parametrize("path", ["../secret.txt", "../state.db", "/etc/passwd", "a/../../state.db", "nope.md", ""])
    async def test_paths_outside_the_history_are_never_served(self, h: Harness, user: httpx.AsyncClient, path: str) -> None:
        (h.session_dir / "secret.txt").write_text("TOP-SECRET-OUTSIDE-SHARED", encoding="utf-8")
        resp = await user.get("/api/shared/file", params={"path": path})
        assert resp.status_code in (400, 403, 404, 422)
        assert "TOP-SECRET-OUTSIDE-SHARED" not in resp.text and "SQLite format 3" not in resp.text

    async def test_unknown_versions_are_404(self, h: Harness, user: httpx.AsyncClient) -> None:
        self.seed_files(h)
        assert (await user.get("/api/shared/file", params={"path": "plan.md", "version": 9})).status_code == 404

    async def test_history_is_listed_oldest_first(self, h: Harness, user: httpx.AsyncClient) -> None:
        self.seed_files(h)
        history = [SharedVersionView.model_validate(v) for v in (await user.get("/api/shared/history", params={"path": "plan.md"})).json()]
        assert [(v.version_num, v.author, v.event_type) for v in history] == [(1, "heron", "created"), (2, "cedar", "modified")]
        assert (await user.get("/api/shared/history", params={"path": "nope.md"})).status_code in (200, 404)

    async def test_diff_matches_the_service(self, h: Harness, user: httpx.AsyncClient) -> None:
        self.seed_files(h)
        resp = await user.get("/api/shared/diff", params={"path": "plan.md", "from_version": 1, "to_version": 2})
        assert resp.status_code == 200
        diff = SharedDiffView.model_validate(resp.json())
        assert diff == h.shared.get_diff("plan.md", 1, 2)
        assert [hunk.kind for hunk in diff.hunks] == ["unchanged", "changed", "unchanged", "added"]
        assert "+B" in diff.unified_diff.splitlines()

    async def test_diff_errors(self, h: Harness, user: httpx.AsyncClient) -> None:
        self.seed_files(h)
        assert (await user.get("/api/shared/diff", params={"path": "plan.md", "from_version": 1, "to_version": 9})).status_code == 404
        assert (await user.get("/api/shared/diff", params={"path": "plan.md"})).status_code == 422
        traversal = await user.get("/api/shared/diff", params={"path": "../state.db", "from_version": 1, "to_version": 2})
        assert traversal.status_code in (400, 403, 404, 422)


# ==================================================================================================
# Agent routes
# ==================================================================================================
class TestAgentRoutes:
    async def test_read_returns_unread_posts_once_and_ranges_again(self, h: Harness, agents: dict[str, httpx.AsyncClient]) -> None:
        h.begin()
        h.engine.post_from_agent("cedar", "hello")
        h.engine.post_from_user("question")
        first = [PostView.model_validate(p) for p in (await agents["heron"].get("/agent/board/read")).json()]
        assert ids(first) == [2, 3]
        assert (await agents["heron"].get("/agent/board/read")).json() == []
        again = [PostView.model_validate(p) for p in (await agents["heron"].get("/agent/board/read", params={"start": 1, "end": 1})).json()]
        assert ids(again) == [1]
        span = (await agents["cedar"].get("/agent/board/read", params={"start": 1, "end": 3})).json()
        assert [p["id"] for p in span] == [1, 2, 3]
        assert h.read_ids("cedar") == {1, 2, 3}

    async def test_post_authors_the_post_wakes_peers_and_validates(self, h: Harness, agents: dict[str, httpx.AsyncClient]) -> None:
        h.begin()
        h.make_idle("cedar")
        resp = await agents["heron"].post("/agent/board/post", json={"body": "@cedar can you check this?"})
        assert resp.status_code == 201
        post = PostView.model_validate(resp.json())
        assert (post.author, post.mentions, post.woke_agents) == ("heron", ["cedar"], ["cedar"])
        assert h.state("cedar") == "wake_in_flight"
        for payload in ({"body": ""}, {"body": " \n "}, {}):
            assert (await agents["heron"].post("/agent/board/post", json=payload)).status_code in (400, 422)
        assert (await agents["heron"].post("/agent/board/post", json={"body": "x" * 65_537})).status_code in (400, 413, 422)
        assert len(h.posts()) == 2

    async def test_status_line_reports_board_and_shared_segments(self, h: Harness, agents: dict[str, httpx.AsyncClient]) -> None:
        h.begin()
        h.engine.post_from_agent("cedar", "@heron ping")
        run_shared_command(h.shared, h.shared_root, "cedar", "c1", start=1, end=2, write={"plan.md": "x"})
        status = StatusLineResponse.model_validate((await agents["heron"].get("/agent/status-line")).json())
        assert status.board_segment == "board: 1 unread (cedar), 1 mentions you"
        assert status.shared_segment == "shared: 1 changed (plan.md by cedar)"
        again = StatusLineResponse.model_validate((await agents["heron"].get("/agent/status-line")).json())
        assert again.shared_segment == ""
        assert again.board_segment == status.board_segment

    async def test_poll_delivers_a_pending_wake_until_it_is_acknowledged(self, h: Harness, agents: dict[str, httpx.AsyncClient]) -> None:
        h.begin()
        h.make_idle("heron")
        h.engine.post_from_agent("cedar", "background chatter")
        mention = h.engine.post_from_agent("cedar", "@heron please look")
        poll = AgentPollResponse.model_validate((await agents["heron"].get("/agent/poll")).json())
        assert poll.wake is not None
        assert (poll.wake.reason, ids(poll.wake.posts), poll.wake.other_unread_count) == ("mention", [mention.id], 1)
        assert poll.wake.wake_seq == h.wake_seq("heron")
        assert (poll.cancel, poll.stop, poll.restart, poll.queued_dms) == (False, False, False, [])
        repeat = AgentPollResponse.model_validate((await agents["heron"].get("/agent/poll")).json())
        assert repeat.wake == poll.wake  # polling is not acknowledging
        assert mention.id in h.unread_ids("heron")

        ack = await agents["heron"].post("/agent/wake-ack", json={"wake_seq": poll.wake.wake_seq})
        assert (ack.status_code, ack.json()) == (200, {"ok": True})
        assert h.state("heron") == "working"
        assert mention.id in h.read_ids("heron")
        assert AgentPollResponse.model_validate((await agents["heron"].get("/agent/poll")).json()).wake is None

    async def test_a_wrong_wake_seq_is_not_acknowledged(self, h: Harness, agents: dict[str, httpx.AsyncClient]) -> None:
        h.engine.post_from_user("go")
        resp = await agents["heron"].post("/agent/wake-ack", json={"wake_seq": h.wake_seq("heron") + 5})
        assert resp.status_code == 409 or resp.json().get("ok") is False
        assert h.state("heron") == "wake_in_flight"
        assert (await agents["heron"].post("/agent/wake-ack", json={})).status_code == 422

    async def test_a_nudge_states_facts_and_carries_no_posts(self, h: Harness, agents: dict[str, httpx.AsyncClient]) -> None:
        h.begin()
        h.engine.post_from_agent("heron", "FYI the lexer is done")
        h.make_idle("cedar", "flint")
        h.finish("heron")
        poll = AgentPollResponse.model_validate((await agents["flint"].get("/agent/poll")).json())
        assert poll.wake is not None
        assert poll.wake.reason == "stall_nudge"
        assert poll.wake.posts == []
        assert poll.wake.other_unread_count == 1
        text = (poll.wake.nudge_text or "").lower()
        assert "idle" in text and "1" in text
        assert not any(word in text for word in ("must", "should", "please", "you need"))

    async def test_queued_direct_messages_are_delivered_once_mid_turn(self, h: Harness, agents: dict[str, httpx.AsyncClient]) -> None:
        h.begin()
        dm = h.engine.send_dm_from_user("heron", "also check the tokenizer")
        poll = AgentPollResponse.model_validate((await agents["heron"].get("/agent/poll")).json())
        assert [d.id for d in poll.queued_dms] == [dm.id]
        assert AgentPollResponse.model_validate((await agents["heron"].get("/agent/poll")).json()).queued_dms == []
        assert h.dm_rows("heron", "user_to_agent")[0]["delivered"] == 1
        end = TurnEndResponse.model_validate((await agents["heron"].post("/agent/turn-end", json={"reply_text": "on it"})).json())
        assert end.action == "idle"  # it was delivered, so the turn end does not start another turn

    async def test_cancel_is_signalled_for_interrupts_and_session_pause_but_not_for_agent_pause(
        self, h: Harness, user: httpx.AsyncClient, agents: dict[str, httpx.AsyncClient]
    ) -> None:
        h.begin()

        async def cancel(name: str) -> bool:
            return AgentPollResponse.model_validate((await agents[name].get("/agent/poll")).json()).cancel

        await user.post("/api/agents/cedar/pause")
        assert await cancel("cedar") is False  # pausing a working agent never interrupts it
        await user.post("/api/agents/heron/interrupt")
        assert await cancel("heron") is True
        h.engine.post_from_user("carry on")  # wakes the interrupted heron
        assert await cancel("heron") is False  # a stale cancel never leaks into the next turn
        await user.post("/api/session/pause")
        assert await cancel("flint") is True

    async def test_turn_end_returns_idle_or_a_new_wake(self, h: Harness, agents: dict[str, httpx.AsyncClient]) -> None:
        h.begin()
        idle = TurnEndResponse.model_validate((await agents["heron"].post("/agent/turn-end", json={"reply_text": "done", "last_seen_post_id": 1})).json())
        assert (idle.action, idle.wake) == ("idle", None)
        post = h.engine.post_from_user("one more thing")
        more = TurnEndResponse.model_validate((await agents["cedar"].post("/agent/turn-end", json={"reply_text": "", "last_seen_post_id": 1})).json())
        assert more.action == "continue"
        assert more.wake is not None and ids(more.wake.posts) == [post.id]

    async def test_heartbeat_and_failure_reports(self, h: Harness, agents: dict[str, httpx.AsyncClient], user: httpx.AsyncClient) -> None:
        beat = await agents["heron"].post("/agent/heartbeat", json={"mono": 1000.0, "wall": 1_800_000_000.0})
        assert (beat.status_code, beat.json()) == (200, {"ok": True})
        assert float(h.agent_row("heron")["last_heartbeat_mono"]) == 1000.0
        assert (await agents["heron"].post("/agent/heartbeat", json={"mono": "soon"})).status_code == 422

        failed = await agents["cedar"].post("/agent/failed", json={"reason": "wrapper crashed", "container_alive": True})
        assert (failed.status_code, failed.json()) == (200, {"ok": True})
        assert h.state("cedar") == "failed"
        assert len(h.system_posts()) == 1
        died = await agents["flint"].post("/agent/failed", json={"reason": "container exited", "container_alive": False})
        assert died.status_code == 200
        assert agent_view(await get_snapshot(user), "flint").container_alive is False

    async def test_command_reports_attribute_shared_changes_to_the_calling_agent_only(
        self, h: Harness, agents: dict[str, httpx.AsyncClient]
    ) -> None:
        start = await agents["heron"].post("/agent/shared/cmd-start", json={"cmd_id": "c-1", "started_mono": 10.0, "command": "echo hi > plan.md"})
        assert start.status_code == 200 and isinstance(start.json()["recorded"], int)
        put_file(h.shared_root, "plan.md", "hi\n")
        end = await agents["heron"].post(
            "/agent/shared/cmd-end",
            json={"cmd_id": "c-1", "ended_mono": 11.0, "exit_code": 0, "changed_paths": ["plan.md", "../state.db"], "deleted_paths": []},
        )
        assert (end.status_code, end.json()) == (200, {"recorded": 1})
        rows = h.db.query_all("SELECT path, author FROM shared_events")
        assert [(r["path"], r["author"]) for r in rows] == [("plan.md", "heron")]


# ==================================================================================================
# SSE
# ==================================================================================================
class TestEventStream:
    async def test_headers_and_authentication(self, app: Any) -> None:
        async with SSEStream(app) as stream:
            assert stream.status == 200
            assert stream.response_headers["content-type"].startswith("text/event-stream")
            assert "no-cache" in stream.response_headers.get("cache-control", "")
        async with SSEStream(app, authenticated=False) as stream:
            assert stream.status == 401

    async def test_the_cookie_authenticates_the_stream(self, app: Any) -> None:
        async with SSEStream(app, authenticated=False, headers={"cookie": f"bh_session={SESSION_SECRET}"}) as stream:
            assert stream.status == 200

    async def test_ids_are_strictly_increasing_and_contiguous_for_a_subscriber(self, h: Harness, app: Any) -> None:
        h.begin()
        async with SSEStream(app) as stream:
            h.engine.post_from_user("one")
            h.engine.post_from_agent("heron", "two")
            h.engine.send_dm_from_user("cedar", "three")
            h.engine.pause_agent("flint")
            frames = await stream.drain(h, "ids")
        assert len(frames) >= 4
        seq = [f.id for f in frames]
        first_id = seq[0]
        assert first_id is not None and None not in seq
        assert seq == list(range(first_id, first_id + len(seq)))
        for frame in frames:
            assert isinstance(frame.json, dict)

    async def test_a_new_connection_without_last_event_id_gets_no_history(self, h: Harness, app: Any) -> None:
        h.engine.post_from_user("before the page was opened")
        async with SSEStream(app) as stream:
            frames = await stream.drain(h, "nohist")
        assert frames == []

    async def test_last_event_id_replays_exactly_what_was_missed_in_order_then_goes_live(self, h: Harness, app: Any) -> None:
        h.begin()
        async with SSEStream(app) as live:
            h.engine.post_from_agent("heron", "seen live")
            seen = await live.drain(h, "a")
        last_seen = seen[-1].id
        assert last_seen is not None

        missed_posts = [h.engine.post_from_agent("heron", f"missed {i}") for i in range(3)]
        h.engine.pause_agent("flint")
        async with SSEStream(app, headers={"Last-Event-ID": str(last_seen)}) as replay:
            marker = "sentinel-b"
            h.engine.post_system_notice(marker)
            frames = await replay.until(lambda f: marker in f.data)
            catchup = frames[:-1]
            assert not any(f.event == "resync_required" for f in frames)
            ids_ = [f.id for f in catchup]
            assert ids_ == list(range(last_seen + 1, last_seen + 1 + len(catchup)))
            texts = [f.data for f in catchup]
            for i, post in enumerate(missed_posts):
                assert any(f"missed {i}" in t for t in texts), (i, post.id)
            order = [next(n for n, t in enumerate(texts) if f"missed {i}" in t) for i in range(3)]
            assert order == sorted(order)
            assert not any("seen live" in t for t in texts)
            h.engine.post_from_agent("cedar", "after the replay")
            live_frames = await replay.until(lambda f: "after the replay" in f.data)
            assert live_frames[-1].id is not None and frames[-1].id is not None
            assert live_frames[-1].id > frames[-1].id

    async def test_replayed_frames_are_identical_to_the_ones_a_live_subscriber_received(self, h: Harness, app: Any) -> None:
        h.begin()
        async with SSEStream(app) as live:
            h.engine.post_from_agent("heron", "payload check @user")
            h.engine.post_from_user("second")
            original = await live.drain(h, "same")
        assert original and original[0].id is not None
        async with SSEStream(app, headers={"Last-Event-ID": str(original[0].id - 1)}) as replay:
            replayed = await replay.until(lambda f: f.id == original[-1].id)
        assert [(f.id, f.event, f.data) for f in replayed] == [(f.id, f.event, f.data) for f in original]

    async def test_last_event_id_equal_to_the_newest_event_replays_nothing(self, h: Harness, app: Any, user: httpx.AsyncClient) -> None:
        h.engine.post_from_user("hello")
        newest = (await get_snapshot(user)).last_event_id
        async with SSEStream(app, headers={"Last-Event-ID": str(newest)}) as stream:
            frames = await stream.drain(h, "none")
        assert frames == []

    async def test_last_event_id_zero_replays_everything_retained(self, h: Harness, app: Any) -> None:
        h.engine.post_from_user("first ever")
        async with SSEStream(app, headers={"Last-Event-ID": "0"}) as stream:
            frames = await stream.until(lambda f: "first ever" in f.data)
        assert frames[0].id == 1

    @pytest.mark.parametrize("bogus", ["999999", "abc", "-5", "1.5"], ids=["future", "garbage", "negative", "float"])
    async def test_an_unusable_last_event_id_asks_the_client_to_resync(self, h: Harness, app: Any, bogus: str) -> None:
        h.engine.post_from_user("hello")
        async with SSEStream(app, headers={"Last-Event-ID": bogus}) as stream:
            assert (await stream.next_frame()).event == "resync_required"

    async def test_a_stale_last_event_id_that_fell_out_of_the_replay_window_asks_for_a_resync(self, h: Harness) -> None:
        sse = make_sse(h.db, replay_limit=3)
        tight = dataclasses.replace(h, sse=sse, engine=SessionEngine(h.db, h.board, h.shared, sse))
        app = build_app(tight)
        for i in range(12):
            tight.engine.post_system_notice(f"notice {i}")
        async with make_client(app, headers=bearer(SESSION_SECRET)) as client:
            newest = (await get_snapshot(client)).last_event_id
        assert newest >= 12

        async with SSEStream(app, headers={"Last-Event-ID": "1"}) as stream:
            assert (await stream.next_frame()).event == "resync_required"
        async with SSEStream(app, headers={"Last-Event-ID": str(newest - 4)}) as stream:  # event newest-3 is gone
            assert (await stream.next_frame()).event == "resync_required"
        async with SSEStream(app, headers={"Last-Event-ID": str(newest - 3)}) as stream:  # still contiguous
            frames = [await stream.next_frame() for _ in range(3)]
            assert [f.id for f in frames] == [newest - 2, newest - 1, newest]
        async with SSEStream(app, headers={"Last-Event-ID": str(newest - 1)}) as stream:
            only = await stream.next_frame()
            assert only.id == newest


# ==================================================================================================
# Notification scoping
# ==================================================================================================
class TestNotifications:
    async def test_an_agent_post_mentioning_user_notifies(self, h: Harness, app: Any) -> None:
        h.begin()
        async with SSEStream(app) as stream:
            plain = h.engine.post_from_agent("heron", "the lexer is ready, @user")
            quoted = h.engine.post_from_agent("cedar", 'cc "@user" for sign-off')
            both = h.engine.post_from_agent("flint", "@user @all @user done")
            frames = await stream.drain(h, "mu")
        got = notifications(frames)
        assert [(n.kind, n.agent_name, n.post_id) for n in got] == [
            ("mention_user", "heron", plain.id),
            ("mention_user", "cedar", quoted.id),
            ("mention_user", "flint", both.id),
        ]
        assert all(n.title and n.body for n in got)

    async def test_the_agent_route_notifies_exactly_like_the_engine(self, h: Harness, app: Any, agents: dict[str, httpx.AsyncClient]) -> None:
        h.begin()
        async with SSEStream(app) as stream:
            resp = await agents["heron"].post("/agent/board/post", json={"body": "ready for review @user"})
            frames = await stream.drain(h, "route")
        assert [(n.kind, n.post_id) for n in notifications(frames)] == [("mention_user", resp.json()["id"])]

    async def test_posts_that_do_not_really_mention_user_never_notify(self, h: Harness, app: Any) -> None:
        h.begin()
        async with SSEStream(app) as stream:
            h.engine.post_from_agent("heron", "> @user earlier\n```\n@user\n```\nnothing for you")
            h.engine.post_from_agent("heron", "mail me at someone@user.example")
            h.engine.post_from_agent("heron", "@users @user-2 @user_x")
            h.engine.post_from_user("@user (the user talking to themselves)")
            h.engine.post_system_notice("@user heads up")
            h.engine.post_from_agent("cedar", "@heron and @all but not the person")
            frames = await stream.drain(h, "nomu")
        assert notifications(frames) == []

    async def test_an_agent_ending_a_dm_turn_notifies_dm_reply(self, h: Harness, app: Any) -> None:
        h.begin()
        h.make_idle("heron")  # cedar and flint keep working so the session cannot settle at the same time
        async with SSEStream(app) as stream:
            h.dm_wake("heron", "what is the status?")
            h.finish("heron", "Here is my answer")
            frames = await stream.drain(h, "dm")
        got = notifications(frames)
        assert [(n.kind, n.agent_name) for n in got] == [("dm_reply", "heron")]
        assert got[0].post_id is None

    async def test_a_dm_delivered_mid_turn_makes_the_turn_end_a_dm_reply(
        self, h: Harness, app: Any, agents: dict[str, httpx.AsyncClient]
    ) -> None:
        h.begin()
        async with SSEStream(app) as stream:
            h.engine.send_dm_from_user("heron", "also check x")
            await agents["heron"].get("/agent/poll")  # delivered into the running turn
            await agents["heron"].post("/agent/turn-end", json={"reply_text": "checked x"})
            frames = await stream.drain(h, "dmq")
        assert [(n.kind, n.agent_name) for n in notifications(frames)] == [("dm_reply", "heron")]

    async def test_ordinary_board_turn_ends_never_notify(self, h: Harness, app: Any) -> None:
        h.begin()
        async with SSEStream(app) as stream:
            h.finish("heron", "Nothing to add")
            h.finish("cedar", "I read the whole board. Here is a long, thoughtful summary nobody asked for.")
            frames = await stream.drain(h, "silent")
        assert notifications(frames) == []

    async def test_the_session_going_quiet_notifies_once_and_only_as_session_quiet(self, h: Harness, app: Any) -> None:
        h.begin()
        h.make_idle("heron", "cedar")
        async with SSEStream(app) as stream:
            h.finish("flint", "Everything looks fine to me")  # last agent to idle, reply is not a notification
            frames = await stream.drain(h, "quiet")
        assert [n.kind for n in notifications(frames)] == ["session_quiet"]
        assert h.session_status() == "quiet"

    async def test_stalling_notifies_once_the_nudge_does_not(self, h: Harness, app: Any) -> None:
        h.begin()
        async with SSEStream(app) as stream:
            h.engine.post_from_agent("heron", "FYI the lexer is done")
            h.make_idle("cedar", "flint")
            h.finish("heron")  # everyone idle, unread posts -> the nudge: no notification
            h.ack("cedar")
            h.ack("flint")
            h.finish("cedar", "")
            h.finish("flint", "")  # still holding unread -> stalled
            frames = await stream.drain(h, "stall")
        assert [n.kind for n in notifications(frames)] == ["session_stalled"]
        assert h.session_status() == "stalled"

    async def test_reading_after_a_nudge_and_settling_quiet_notifies_quiet_not_stalled(self, h: Harness, app: Any) -> None:
        h.begin()
        async with SSEStream(app) as stream:
            h.engine.post_from_agent("heron", "FYI the lexer is done")
            h.make_idle("cedar", "flint")
            h.finish("heron")
            h.ack("cedar")
            h.ack("flint")
            h.board.read_unread("cedar")
            h.board.read_unread("flint")
            h.finish("cedar")
            h.finish("flint")
            frames = await stream.drain(h, "nudgequiet")
        assert [n.kind for n in notifications(frames)] == ["session_quiet"]

    async def test_spend_milestones_notify_only_when_a_step_was_crossed(self, h: Harness, app: Any) -> None:
        totals = SpendTotals(cost_usd=5.2)
        async with SSEStream(app) as stream:
            h.engine.on_usage_recorded(SpendSummary(agent_name="heron", agent_spend=totals, session_total_usd=4.9, new_milestone_usd=None))
            h.engine.on_usage_recorded(SpendSummary(agent_name="heron", agent_spend=totals, session_total_usd=5.2, new_milestone_usd=5.0))
            frames = await stream.drain(h, "spend")
        got = notifications(frames)
        assert [(n.kind, n.milestone_usd) for n in got] == [("spend_milestone", 5.0)]
        assert got[0].title and got[0].body

    async def test_nothing_else_the_engine_does_ever_notifies(self, h: Harness, app: Any) -> None:
        async with SSEStream(app) as stream:
            h.begin()
            h.engine.post_from_user("a plain user post")
            h.engine.post_from_agent("heron", "an unmentioned agent post")
            h.engine.send_dm_from_user("cedar", "hello cedar")
            h.engine.pause_agent("flint")
            h.engine.unpause_agent("flint")
            h.engine.interrupt_agent("cedar")
            h.engine.mark_agent_failed("heron", "boom")
            h.engine.restart_agent("heron")
            frames = await stream.drain(h, "none")
        assert notifications(frames) == []


# ==================================================================================================
# In-session CLI
# ==================================================================================================
class SyncASGIBridge(httpx.BaseTransport):
    """Let the synchronous CLI talk straight to the ASGI app (no sockets)."""

    def __init__(self, app: Any) -> None:
        self._app = app

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        async def go() -> httpx.Response:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self._app), base_url="http://localhost:8123") as c:
                return await c.request(request.method, str(request.url), headers=request.headers, content=request.read())

        reply = asyncio.run(go())
        skip = {"content-length", "content-encoding", "transfer-encoding"}
        headers = [(k, v) for k, v in reply.headers.multi_items() if k.lower() not in skip]
        return httpx.Response(reply.status_code, headers=headers, content=reply.content, request=request)


@dataclass
class CliResult:
    code: int
    out: str
    err: str


CLI_ENV = {"BOARD_HARNESS_URL": LOCAL_ORIGIN, "BOARD_HARNESS_SESSION_SECRET": SESSION_SECRET}


async def run_cli(
    app: Any,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *argv: str,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
) -> CliResult:
    if stdin is not None:
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    capsys.readouterr()

    def invoke() -> int:
        with httpx.Client(transport=SyncASGIBridge(app), base_url=LOCAL_ORIGIN) as client:
            try:
                return int(cli_main(list(argv), env=CLI_ENV if env is None else env, client=client) or 0)
            except SystemExit as exc:
                return int(exc.code) if isinstance(exc.code, int) else 1

    code = await asyncio.to_thread(invoke)
    captured = capsys.readouterr()
    assert SESSION_SECRET not in captured.out + captured.err, "the CLI must never print the session secret"
    return CliResult(code, captured.out, captured.err)


class TestSessionCli:
    async def test_post_forwards_the_text_as_the_user(self, h: Harness, app: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
        result = await run_cli(app, capsys, monkeypatch, "post", 'He said "hi" & left; $HOME `date`')
        assert result.code == 0, result.err
        (post,) = h.posts()
        assert (post.author, post.body) == ("user", 'He said "hi" & left; $HOME `date`')
        assert sorted(post.woke_agents) == sorted(AGENT_NAMES)

    async def test_post_reads_standard_input_when_no_text_is_given(self, h: Harness, app: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
        result = await run_cli(app, capsys, monkeypatch, "post", stdin="first line\nsecond line\n")
        assert result.code == 0, result.err
        assert h.posts()[0].body.strip() == "first line\nsecond line"

    async def test_a_blank_post_is_refused_and_nothing_is_posted(self, h: Harness, app: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
        for argv, stdin in ((("post", "   "), None), (("post",), "\n  \n")):
            result = await run_cli(app, capsys, monkeypatch, *argv, stdin=stdin)
            assert result.code != 0
            assert result.err.strip()
        assert h.posts() == []

    async def test_message_goes_to_one_agent_and_never_the_board(self, h: Harness, app: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
        result = await run_cli(app, capsys, monkeypatch, "message", "heron", "please look at the lexer")
        assert result.code == 0, result.err
        assert [(r["direction"], r["body"]) for r in h.dm_rows("heron")] == [("user_to_agent", "please look at the lexer")]
        assert h.state("heron") == "wake_in_flight"
        assert h.state("cedar") == "idle"
        assert h.posts() == []

    async def test_message_failures_are_nonzero_exits(self, h: Harness, app: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
        h.engine.mark_agent_failed("cedar", "oom")
        for argv in (("message", "cedar", "hello"), ("message", "ghost", "hello")):
            result = await run_cli(app, capsys, monkeypatch, *argv)
            assert result.code != 0 and result.err.strip(), argv
        assert h.dm_rows("cedar") == []
        for argv in (("message",), ("message", "heron")):
            assert (await run_cli(app, capsys, monkeypatch, *argv)).code == 2

    async def test_interrupt_pause_and_unpause_an_agent(self, h: Harness, app: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
        h.begin()
        h.make_idle("cedar")
        assert (await run_cli(app, capsys, monkeypatch, "pause", "cedar")).code == 0
        assert h.state("cedar") == "paused"
        assert (await run_cli(app, capsys, monkeypatch, "unpause", "cedar")).code == 0
        assert h.state("cedar") == "idle"
        assert (await run_cli(app, capsys, monkeypatch, "interrupt", "heron")).code == 0
        assert h.state("heron") == "idle"
        assert (await run_cli(app, capsys, monkeypatch, "interrupt", "ghost")).code != 0
        assert (await run_cli(app, capsys, monkeypatch, "interrupt")).code == 2

    async def test_pause_and_unpause_without_an_agent_control_the_session(self, h: Harness, app: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
        h.begin()
        assert (await run_cli(app, capsys, monkeypatch, "pause")).code == 0
        assert h.session_status() == "paused"
        assert (await run_cli(app, capsys, monkeypatch, "unpause")).code == 0
        assert h.session_status() != "paused"

    async def test_read_prints_posts_with_number_author_and_timestamp(self, h: Harness, app: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
        h.begin("Plan the parser")
        h.engine.post_from_agent("heron", "Parser plan\nline two")
        h.engine.post_from_agent("cedar", "Looks good")
        result = await run_cli(app, capsys, monkeypatch, "read")
        assert result.code == 0, result.err
        headers = re.findall(r"^#(\d+) (\S+) (\S+)$", result.out, flags=re.MULTILINE)
        assert [(i, a) for i, a, _ in headers] == [("1", "user"), ("2", "heron"), ("3", "cedar")]
        assert all(re.fullmatch(r"\d{4}-\d{2}-\d{2}T[\d:.]+Z", ts) for _, _, ts in headers)
        assert "Parser plan\nline two" in result.out

    async def test_read_filters_by_author_text_and_range(self, h: Harness, app: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
        h.begin("Plan the parser")
        h.engine.post_from_agent("heron", "Parser plan")
        h.engine.post_from_agent("cedar", "Looks good")
        h.engine.post_from_agent("heron", "Second thought")

        def numbers(out: str) -> list[int]:
            return [int(n) for n in re.findall(r"^#(\d+) ", out, flags=re.MULTILINE)]

        assert numbers((await run_cli(app, capsys, monkeypatch, "read", "--author", "heron")).out) == [2, 4]
        assert numbers((await run_cli(app, capsys, monkeypatch, "read", "--search", "PARSER")).out) == [1, 2]
        assert numbers((await run_cli(app, capsys, monkeypatch, "read", "3")).out) == [3]
        assert numbers((await run_cli(app, capsys, monkeypatch, "read", "2-3")).out) == [2, 3]

    async def test_status_shows_every_agent_with_model_state_and_spend(self, h: Harness, app: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
        for agent, route, model, cost, known in (
            ("heron", "anthropic", "claude-opus-5-5", 1.75, 1),
            ("cedar", "gemini", "gemini-4-neon", 0.0, 0),
        ):
            h.db.execute(
                "INSERT INTO spend_ledger (agent_name, provider_route, model_id, input_tokens, output_tokens, cost_usd,"
                " cost_known, created_at) VALUES (?, ?, ?, 1200, 300, ?, ?, '2026-12-05T10:00:00.000Z')",
                (agent, route, model, cost, known),
            )
        h.engine.pause_agent("flint")
        result = await run_cli(app, capsys, monkeypatch, "status")
        assert result.code == 0, result.err
        lines = result.out.splitlines()
        heron = next(line for line in lines if "heron" in line)
        cedar = next(line for line in lines if "cedar" in line)
        flint = next(line for line in lines if "flint" in line)
        assert "Claude Opus 5.5" in heron and "idle" in heron and "$1.75" in heron
        assert "Gemini 4 Neon" in cedar and "cost unknown" in cedar
        assert "paused" in flint and "GPT-6.1 Sol" in flint
        assert SESSION_TITLE in result.out
        assert "open" in result.out and "active" in result.out
        assert result.out.count("$1.75") >= 2  # heron's line and the session total

    async def test_open_prints_a_fresh_single_use_link(self, h: Harness, app: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
        first = await run_cli(app, capsys, monkeypatch, "open")
        second = await run_cli(app, capsys, monkeypatch, "open")
        assert first.code == second.code == 0
        links = [re.search(r"http://localhost(?::\d+)?/#([A-Za-z0-9_\-]+)", r.out) for r in (first, second)]
        assert all(links)
        nonces = [m.group(1) for m in links if m]
        assert nonces[0] != nonces[1]
        async with make_client(app) as anonymous:
            assert (await anonymous.post("/api/auth/exchange", json={"nonce": nonces[0]})).status_code == 200
            assert (await anonymous.post("/api/auth/exchange", json={"nonce": nonces[0]})).status_code == 401

    async def test_unknown_commands_and_missing_arguments_exit_2_without_touching_the_server(
        self, h: Harness, app: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for argv in ((), ("frobnicate",), ("post", "--no-such-flag", "x")):
            result = await run_cli(app, capsys, monkeypatch, *argv)
            assert result.code == 2, argv
            assert result.err.strip(), argv
        assert h.posts() == []
        assert {h.state(n) for n in h.agents} == {"idle"}

    async def test_a_missing_or_wrong_secret_fails_without_leaking_it(self, h: Harness, app: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
        missing = await run_cli(app, capsys, monkeypatch, "post", "hello", env={"BOARD_HARNESS_URL": LOCAL_ORIGIN})
        assert missing.code != 0
        assert "BOARD_HARNESS_SESSION_SECRET" in missing.err
        wrong = await run_cli(
            app, capsys, monkeypatch, "post", "hello",
            env={"BOARD_HARNESS_URL": LOCAL_ORIGIN, "BOARD_HARNESS_SESSION_SECRET": "definitely-not-the-secret"},
        )
        assert wrong.code != 0
        assert "definitely-not-the-secret" not in wrong.out + wrong.err
        assert h.posts() == []
