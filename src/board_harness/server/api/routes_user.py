"""User-facing REST and SSE API routes (`/api/*`)."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from board_harness.core.models import (
    AgentStepView,
    AgentView,
    DirectMessageView,
    PostView,
    SessionSnapshot,
    SharedDiffView,
    SharedFileContentView,
    SharedFileView,
    SharedVersionView,
)
from board_harness.server.api.auth import SESSION_COOKIE_NAME, AuthContext
from board_harness.server.api.sse import SSEBus
from board_harness.server.board.service import BoardService
from board_harness.server.shared.attribution import SharedFolderService
from board_harness.server.state.engine import (
    AgentFailedError,
    AgentNotFoundError,
    InvalidAgentStateError,
    SessionEngine,
    SessionPausedError,
)


class _ExchangeRequest(BaseModel):
    nonce: str


class _BodyRequest(BaseModel):
    body: str


def build_user_router(
    *,
    auth: AuthContext,
    engine: SessionEngine,
    board: BoardService,
    shared: SharedFolderService,
    sse: SSEBus,
    session_dir: Path | None = None,
    on_stop: Callable[[], None] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api", tags=["user"])

    def require_user(request: Request) -> None:
        auth.require_user(request)

    def require_bearer_secret(request: Request) -> None:
        auth.require_bearer_session_secret(request)

    @router.get("/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    @router.post("/auth/exchange")
    def auth_exchange(req: _ExchangeRequest, request: Request, response: Response) -> dict[str, bool]:
        if not req.nonce or not auth.exchange_nonce(req.nonce):
            raise HTTPException(status_code=401, detail="Invalid or already-used nonce.")
        auth.pin_host_from_header(request.headers.get("host"))
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=auth.session_secret,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return {"ok": True}

    @router.post("/auth/nonce", dependencies=[Depends(require_bearer_secret)])
    def auth_mint_nonce() -> dict[str, Any]:
        return auth.mint_nonce()

    def _scrub_obj(val: Any) -> Any:
        if isinstance(val, str):
            return auth.scrubber.scrub(val)
        if isinstance(val, list):
            return [_scrub_obj(item) for item in val]
        if isinstance(val, dict):
            return {k: _scrub_obj(v) for k, v in val.items()}
        return val

    @router.get("/snapshot", response_model=SessionSnapshot, dependencies=[Depends(require_user)])
    def get_snapshot() -> SessionSnapshot:
        # Capture the SSE cursor before reading snapshot state so any event emitted
        # concurrently during snapshot assembly is replayed on SSE connect instead of lost.
        cursor_before = sse.last_event_id()
        snap = engine.get_snapshot()
        if snap.last_event_id > cursor_before:
            snap = snap.model_copy(update={"last_event_id": cursor_before})
        return SessionSnapshot.model_validate(_scrub_obj(snap.model_dump(mode="python")))

    @router.get("/events", dependencies=[Depends(require_user)])
    async def get_events(
        request: Request,
        last_event_id: str | None = Query(default=None),
    ) -> StreamingResponse:
        # Header takes precedence (native EventSource automatic reconnects), falling back
        # to the query cursor for initial snapshot -> live SSE handoff.
        cursor = request.headers.get("last-event-id")
        if cursor is None or cursor == "":
            cursor = last_event_id
        return StreamingResponse(
            sse.subscribe(cursor),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.get("/posts", response_model=list[PostView], dependencies=[Depends(require_user)])
    def list_posts(
        search: str | None = Query(default=None),
        author: str | None = Query(default=None),
    ) -> list[PostView]:
        posts = board.list_posts(search=search, author=author)
        return [PostView.model_validate(_scrub_obj(p.model_dump(mode="python"))) for p in posts]

    @router.post("/posts", response_model=PostView, status_code=201, dependencies=[Depends(require_user)])
    def create_post(req: _BodyRequest) -> PostView:
        try:
            return engine.post_from_user(req.body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post(
        "/agents/{name}/messages",
        response_model=DirectMessageView,
        status_code=201,
        dependencies=[Depends(require_user)],
    )
    def send_agent_message(name: str, req: _BodyRequest) -> DirectMessageView:
        try:
            return engine.send_dm_from_user(name, req.body)
        except AgentNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentFailedError, SessionPausedError, InvalidAgentStateError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/agents/{name}/interrupt", response_model=AgentView, dependencies=[Depends(require_user)])
    def interrupt_agent(name: str) -> AgentView:
        try:
            return engine.interrupt_agent(name)
        except AgentNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/agents/{name}/pause", response_model=AgentView, dependencies=[Depends(require_user)])
    def pause_agent(name: str) -> AgentView:
        try:
            return engine.pause_agent(name)
        except AgentNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/agents/{name}/unpause", response_model=AgentView, dependencies=[Depends(require_user)])
    def unpause_agent(name: str) -> AgentView:
        try:
            return engine.unpause_agent(name)
        except AgentNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/agents/{name}/restart", response_model=AgentView, dependencies=[Depends(require_user)])
    def restart_agent(
        name: str,
        request: Request,
        container_started: bool = Query(default=False),
    ) -> AgentView:
        try:
            current = engine.get_agent_view(name)
        except AgentNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        launcher_confirmed = container_started and auth.verify_session_secret(
            auth.extract_bearer(request)
        )
        if not current.container_alive and not launcher_confirmed:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Container for agent {name!r} is not running. "
                    f"Run `board-harness restart {name}` from your terminal to restart it."
                ),
            )
        try:
            return engine.restart_agent(name, container_alive=True)
        except InvalidAgentStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get(
        "/agents/{name}/transcript",
        response_model=list[AgentStepView],
        dependencies=[Depends(require_user)],
    )
    def get_agent_transcript(name: str) -> list[AgentStepView]:
        try:
            steps = engine.get_agent_transcript(name)
            return [AgentStepView.model_validate(_scrub_obj(s.model_dump(mode="python"))) for s in steps]
        except AgentNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/agents/{name}/commands/{cmd_id}/output", dependencies=[Depends(require_user)])
    def get_command_output(name: str, cmd_id: str) -> dict[str, str]:
        try:
            rec = engine.get_command_output_record(name, cmd_id)
        except AgentNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if rec is None:
            raise HTTPException(status_code=404, detail=f"Command {cmd_id!r} not found.")
        preview, full_path = rec
        output = preview
        validated = SessionEngine._validate_output_path(name, full_path, session_dir)
        if validated is not None:
            file_path = Path(validated)
            if file_path.is_file() and not file_path.is_symlink():
                try:
                    output = file_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    output = preview
        return {"cmd_id": cmd_id, "output": auth.scrubber.scrub(output)}

    @router.post("/session/pause", response_model=SessionSnapshot, dependencies=[Depends(require_user)])
    def pause_session() -> SessionSnapshot:
        return engine.pause_session()

    @router.post("/session/unpause", response_model=SessionSnapshot, dependencies=[Depends(require_user)])
    def unpause_session() -> SessionSnapshot:
        return engine.unpause_session()

    @router.post("/session/stop", dependencies=[Depends(require_user)])
    def stop_session() -> dict[str, bool]:
        engine.request_stop()
        sse.publish("session_stopping", {"stopping": True})
        sse.close()
        if on_stop is not None:
            on_stop()
        return {"stopping": True}

    @router.get("/shared/files", response_model=list[SharedFileView], dependencies=[Depends(require_user)])
    def list_shared_files() -> list[SharedFileView]:
        return shared.list_files()

    @router.get("/shared/file", response_model=SharedFileContentView, dependencies=[Depends(require_user)])
    def get_shared_file(
        path: str = Query(...),
        version: int | None = Query(default=None),
    ) -> SharedFileContentView:
        try:
            return shared.get_file_content(path, version=version)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (FileNotFoundError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get(
        "/shared/history",
        response_model=list[SharedVersionView],
        dependencies=[Depends(require_user)],
    )
    def get_shared_history(path: str = Query(...)) -> list[SharedVersionView]:
        try:
            return shared.get_history(path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/shared/diff", response_model=SharedDiffView, dependencies=[Depends(require_user)])
    def get_shared_diff(
        path: str = Query(...),
        from_version: int = Query(...),
        to_version: int = Query(...),
    ) -> SharedDiffView:
        try:
            return shared.get_diff(path, from_version, to_version)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (FileNotFoundError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return router
