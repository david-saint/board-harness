"""Fixtures for the ``tests/server_core`` suites.

Everything lives under ``tmp_path``: a throw-away session folder holding ``state.db``, ``shared/`` and the
content-addressed ``store/``.  No test sleeps; the SSE bus, engine and shared service are the real objects
wired exactly as the server wires them.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from sc_support import (
    AGENT_NAMES,
    Harness,
    make_sse,
    seed_agent,
    seed_session,
)

from board_harness.core.db import Database

# isort: split
from board_harness.server.board.service import BoardService
from board_harness.server.shared.attribution import SharedFolderService
from board_harness.server.state.engine import SessionEngine


@pytest.fixture
def session_dir(tmp_path: Path) -> Path:
    path = tmp_path / "session"
    (path / "shared").mkdir(parents=True)
    (path / "store").mkdir()
    return path


@pytest.fixture
def db(session_dir: Path) -> Iterator[Database]:
    database = Database(session_dir / "state.db")
    database.init_schema()
    seed_session(database)
    for name in AGENT_NAMES:
        seed_agent(database, name)
    yield database
    database.close()


@pytest.fixture
def board(db: Database) -> BoardService:
    return BoardService(db)


@pytest.fixture
def h(db: Database, board: BoardService, session_dir: Path) -> Harness:
    shared_root = session_dir / "shared"
    store_dir = session_dir / "store"
    shared = SharedFolderService(db, shared_root, store_dir)
    sse = make_sse(db)
    engine = SessionEngine(db, board, shared, sse)
    return Harness(
        db=db,
        board=board,
        shared=shared,
        sse=sse,
        engine=engine,
        session_dir=session_dir,
        shared_root=shared_root,
        store_dir=store_dir,
    )


@pytest.fixture
def make_shared(h: Harness) -> Callable[..., SharedFolderService]:
    """Factory for extra ``SharedFolderService`` instances over the same db / folders."""

    def factory(**kwargs: object) -> SharedFolderService:
        return SharedFolderService(h.db, h.shared_root, h.store_dir, **kwargs)  # type: ignore[arg-type]

    return factory
