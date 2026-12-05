"""Agent-internal RPC routes (`/agent/*`) authenticated strictly by per-agent bearer token."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from board_harness.core.models import (
    AgentPollResponse,
    CommandEndRequest,
    CommandStartRequest,
    HeartbeatRequest,
    PostView,
    StatusLineResponse,
    TurnEndRequest,
    TurnEndResponse,
)
from board_harness.server.api.auth import AuthContext
from board_harness.server.board.service import BoardService
from board_harness.server.state.engine import InvalidAgentStateError, SessionEngine


class _AgentPostRequest(BaseModel):
    body: str


class _WakeAckRequest(BaseModel):
    wake_seq: int


class _AgentFailedRequest(BaseModel):
    reason: str
    container_alive: bool = True


def build_agent_router(
    *,
    auth: AuthContext,
    engine: SessionEngine,
    board: BoardService,
    session_dir: Path | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/agent", tags=["agent"])

    def require_agent(request: Request) -> str:
        return auth.require_agent(request)

    @router.get("/board/read", response_model=list[PostView])
    def read_board(
        agent_name: str = Depends(require_agent),
        start: int | None = Query(default=None),
        end: int | None = Query(default=None),
    ) -> list[PostView]:
        if start is not None or end is not None:
            s = start if start is not None else 1
            e = end if end is not None else s
            return board.read_range(agent_name, s, e, mark_read=True)
        return board.read_unread(agent_name, mark_read=True)

    def _scrub_obj(val: Any) -> Any:
        if isinstance(val, str):
            return auth.scrubber.scrub(val)
        if isinstance(val, list):
            return [_scrub_obj(item) for item in val]
        if isinstance(val, dict):
            return {k: _scrub_obj(v) for k, v in val.items()}
        return val

    @router.post("/board/post", response_model=PostView, status_code=201)
    def post_board(
        req: _AgentPostRequest,
        agent_name: str = Depends(require_agent),
    ) -> PostView:
        try:
            return engine.post_from_agent(agent_name, auth.scrubber.scrub(req.body))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/status-line", response_model=StatusLineResponse)
    def status_line(agent_name: str = Depends(require_agent)) -> StatusLineResponse:
        return engine.fetch_status_line(agent_name)

    @router.get("/poll", response_model=AgentPollResponse)
    def poll(agent_name: str = Depends(require_agent)) -> AgentPollResponse:
        return engine.poll_agent(agent_name)

    @router.post("/wake-ack", response_model=None)
    def wake_ack(
        req: _WakeAckRequest,
        agent_name: str = Depends(require_agent),
    ) -> JSONResponse | dict[str, bool]:
        ok = engine.ack_wake(agent_name, req.wake_seq)
        if not ok:
            return JSONResponse(status_code=409, content={"ok": False})
        return {"ok": True}

    @router.post("/turn-end", response_model=TurnEndResponse)
    def turn_end(
        req: TurnEndRequest,
        agent_name: str = Depends(require_agent),
    ) -> TurnEndResponse:
        try:
            return engine.complete_turn(
                agent_name,
                auth.scrubber.scrub(req.reply_text),
                last_seen_post_id=req.last_seen_post_id,
            )
        except InvalidAgentStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/events")
    def post_events(
        payload: dict[str, Any],
        agent_name: str = Depends(require_agent),
    ) -> dict[str, bool]:
        engine.record_agent_event(agent_name, _scrub_obj(payload))
        return {"ok": True}

    @router.post("/shared/cmd-start")
    def cmd_start(
        req: CommandStartRequest,
        agent_name: str = Depends(require_agent),
    ) -> dict[str, int]:
        scrubbed_req = req.model_copy(
            update={
                "description": auth.scrubber.scrub(req.description),
                "command": auth.scrubber.scrub(req.command),
            }
        )
        recorded = engine.record_command_start(agent_name, scrubbed_req)
        return {"recorded": recorded}

    @router.post("/shared/cmd-end")
    def cmd_end(
        req: CommandEndRequest,
        agent_name: str = Depends(require_agent),
    ) -> dict[str, int]:
        scrubbed_req = req.model_copy(
            update={"output_preview": auth.scrubber.scrub(req.output_preview)}
        )
        recorded = engine.record_command_end(agent_name, scrubbed_req, session_dir=session_dir)
        return {"recorded": recorded}

    @router.post("/heartbeat")
    def heartbeat(
        req: HeartbeatRequest,
        agent_name: str = Depends(require_agent),
    ) -> dict[str, bool]:
        engine.record_heartbeat(agent_name, req.mono, req.wall)
        return {"ok": True}

    @router.post("/failed")
    def report_failed(
        req: _AgentFailedRequest,
        agent_name: str = Depends(require_agent),
    ) -> dict[str, bool]:
        engine.mark_agent_failed(
            agent_name,
            auth.scrubber.scrub(req.reason),
            container_alive=req.container_alive,
        )
        return {"ok": True}

    return router
