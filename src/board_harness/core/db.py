"""Single-writer SQLite persistence with DELETE journal mode and EXCLUSIVE locking.

Avoids WAL (-shm shared-memory) hazards on Docker Desktop VirtioFS bind mounts (including
external drives such as `/Volumes/External SSD`).
"""
from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SCHEMA_PATH = REPO_ROOT / "contracts" / "schema.sql"


class Database:
    """Thread-safe single-connection SQLite wrapper using DELETE + EXCLUSIVE locking."""

    def __init__(self, db_path: Path, schema_path: Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.schema_path = schema_path or DEFAULT_SCHEMA_PATH
        self._lock = threading.RLock()
        self._tx_depth = 0
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.db_path),
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()

    def _configure_pragmas(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode = DELETE")
            self._conn.execute("PRAGMA locking_mode = EXCLUSIVE")
            self._conn.execute("PRAGMA synchronous = FULL")
            self._conn.execute("PRAGMA foreign_keys = ON")

    def pragma_values(self) -> dict[str, Any]:
        with self._lock:
            return {
                "journal_mode": str(self._conn.execute("PRAGMA journal_mode").fetchone()[0]).lower(),
                "locking_mode": str(self._conn.execute("PRAGMA locking_mode").fetchone()[0]).lower(),
                "synchronous": int(self._conn.execute("PRAGMA synchronous").fetchone()[0]),
                "foreign_keys": int(self._conn.execute("PRAGMA foreign_keys").fetchone()[0]),
            }

    def init_schema(self) -> None:
        ddl = self.schema_path.read_text(encoding="utf-8")
        with self._lock:
            self._conn.executescript(ddl)
            self._configure_pragmas()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            outermost = self._tx_depth == 0
            if outermost:
                self._conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield self._conn
            except BaseException:
                self._tx_depth -= 1
                if outermost:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                self._tx_depth -= 1
                if outermost:
                    self._conn.execute("COMMIT")

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params).fetchall())

    def close(self) -> None:
        with self._lock:
            self._conn.close()
