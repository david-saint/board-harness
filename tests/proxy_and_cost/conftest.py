"""Fixtures private to ``tests/proxy_and_cost``.

Kept deliberately thin: the interesting code lives in ``proxy_cost_support`` so the three suites can share
seeding and wire fixtures without importing from a ``conftest`` module (which would collide with the other
test lanes' ``conftest.py`` files under pytest's default ``prepend`` import mode).
"""
from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from proxy_cost_support import SeededSession, seed_session

from board_harness.core.db import Database


@pytest.fixture
def seeded(tmp_db: Database) -> SeededSession:
    """``session_meta`` (open network, $5 alert step) + four agents (heron/cedar/flint/wren), all ``working``."""
    return seed_session(tmp_db)


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """A directory with a *short* absolute path.

    ``AF_UNIX`` socket paths are capped at 104 bytes on macOS (108 on Linux) and pytest's ``tmp_path`` for
    long test names routinely exceeds that, so the key-vault tests cannot use it.
    """
    base = "/tmp" if os.path.isdir("/tmp") else None
    path = Path(tempfile.mkdtemp(prefix="bhv-", dir=base)).resolve()
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
