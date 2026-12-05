"""Shared pytest fixtures for board-harness."""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from board_harness.core.db import Database


@pytest.fixture
def tmp_db(tmp_path: Path) -> Iterator[Database]:
    db = Database(tmp_path / "state.db")
    db.init_schema()
    yield db
    db.close()
