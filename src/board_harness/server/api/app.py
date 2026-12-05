"""FastAPI application factory wiring control-plane routes, proxy router, auth, and static UI."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from board_harness.core.db import Database
from board_harness.core.scrubber import TokenScrubber
from board_harness.server.api.auth import AuthContext, HostOriginMiddleware
from board_harness.server.api.routes_agent import build_agent_router
from board_harness.server.api.routes_user import build_user_router
from board_harness.server.api.sse import SSEBus
from board_harness.server.board.service import BoardService
from board_harness.server.shared.attribution import SharedFolderService
from board_harness.server.state.engine import SessionEngine


def create_app(
    db: Database,
    engine: SessionEngine,
    board: BoardService,
    shared: SharedFolderService,
    sse: SSEBus,
    vault: Any = None,
    proxy: Any = None,
    session_secret: str = "",
    agent_tokens: dict[str, str] | None = None,
    *,
    session_dir: Path | None = None,
    port: int = 8080,
    testing: bool = False,
    on_stop: Callable[[], None] | None = None,
    static_dir: Path | None = None,
    scrubber: TokenScrubber | None = None,
) -> FastAPI:
    """Create the board-harness FastAPI ASGI application."""
    tok_scrubber = scrubber if scrubber is not None else TokenScrubber()
    if session_secret:
        tok_scrubber.add(session_secret)
    for tok in (agent_tokens or {}).values():
        tok_scrubber.add(tok)
    sse.set_scrubber(tok_scrubber)

    auth = AuthContext(
        db=db,
        session_secret=session_secret,
        scrubber=tok_scrubber,
        port=port,
    )

    app = FastAPI(title="board-harness", version="0.1.0")
    app.add_middleware(HostOriginMiddleware, testing=testing)

    app.state.db = db
    app.state.engine = engine
    app.state.board = board
    app.state.shared = shared
    app.state.sse = sse
    app.state.vault = vault
    app.state.proxy = proxy
    app.state.auth = auth
    app.state.scrubber = tok_scrubber

    app.include_router(
        build_user_router(
            auth=auth,
            engine=engine,
            board=board,
            shared=shared,
            sse=sse,
            session_dir=session_dir,
            on_stop=on_stop,
        )
    )
    app.include_router(
        build_agent_router(
            auth=auth,
            engine=engine,
            board=board,
            session_dir=session_dir,
        )
    )

    if proxy is not None and hasattr(proxy, "router"):
        app.include_router(proxy.router)

    if static_dir is not None and static_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="static-ui")

    return app
