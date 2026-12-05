"""Board persistence, post validation, per-agent read tracking, and search."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable

from board_harness.core.db import Database
from board_harness.core.models import PostView, UnreadSummary, utc_now_iso
from board_harness.server.board.mentions import parse_mentions


class BoardService:
    """Single-writer board service backed by SQLite."""

    MAX_POST_BYTES: int = 65_536

    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _row_to_post(row: sqlite3.Row) -> PostView:
        return PostView(
            id=int(row["id"]),
            author=str(row["author"]),
            body=str(row["body"]),
            mentions=list(json.loads(row["mentions_json"])),
            woke_agents=list(json.loads(row["woke_agents_json"])),
            notified_user=bool(row["notified_user"]),
            referenced_files=list(json.loads(row["referenced_files_json"])),
            created_at=str(row["created_at"]),
        )

    @classmethod
    def validate_body(cls, body: str) -> bytes:
        """Validate a post body (non-empty, valid UTF-8, <= MAX_POST_BYTES)."""
        if not isinstance(body, str) or not body.strip():
            raise ValueError("Post body cannot be empty or whitespace-only.")
        encoded = body.encode("utf-8")
        if len(encoded) > cls.MAX_POST_BYTES:
            raise ValueError(
                f"Post body exceeds {cls.MAX_POST_BYTES} UTF-8 bytes (got {len(encoded)} bytes)."
            )
        return encoded

    def create_post(
        self,
        author: str,
        body: str,
        *,
        valid_agent_names: set[str],
        woke_agents: list[str] | None = None,
        notified_user: bool = False,
        referenced_files: list[str] | None = None,
    ) -> PostView:
        self.validate_body(body)
        mentions = parse_mentions(body, valid_agent_names)
        woke_list = list(woke_agents) if woke_agents is not None else []
        ref_files = list(referenced_files) if referenced_files is not None else []
        now = utc_now_iso()

        with self.db.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO posts (author, body, mentions_json, woke_agents_json, notified_user, "
                "referenced_files_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    author,
                    body,
                    json.dumps(mentions),
                    json.dumps(woke_list),
                    int(bool(notified_user)),
                    json.dumps(ref_files),
                    now,
                ),
            )
            post_id = int(cur.lastrowid)  # type: ignore[arg-type]
            if author in valid_agent_names:
                conn.execute(
                    "INSERT OR IGNORE INTO post_reads (agent_name, post_id, read_at) VALUES (?, ?, ?)",
                    (author, post_id, now),
                )

        return PostView(
            id=post_id,
            author=author,
            body=body,
            mentions=mentions,
            woke_agents=woke_list,
            notified_user=bool(notified_user),
            referenced_files=ref_files,
            created_at=now,
        )

    def update_post_woke(self, post_id: int, woke_agents: list[str], *, notified_user: bool | None = None) -> None:
        """Update post wake/notification metadata atomically (used by SessionEngine)."""
        with self.db.transaction() as conn:
            if notified_user is None:
                conn.execute(
                    "UPDATE posts SET woke_agents_json = ? WHERE id = ?",
                    (json.dumps(list(woke_agents)), post_id),
                )
            else:
                conn.execute(
                    "UPDATE posts SET woke_agents_json = ?, notified_user = ? WHERE id = ?",
                    (json.dumps(list(woke_agents)), int(bool(notified_user)), post_id),
                )

    def get_posts_by_ids(self, post_ids: Iterable[int]) -> list[PostView]:
        ids = [int(i) for i in post_ids]
        if not ids:
            return []
        placeholders = ", ".join("?" for _ in ids)
        rows = self.db.query_all(
            f"SELECT * FROM posts WHERE id IN ({placeholders}) ORDER BY id ASC",
            tuple(ids),
        )
        return [self._row_to_post(r) for r in rows]

    def read_unread(self, agent_name: str, *, mark_read: bool = True) -> list[PostView]:
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT p.* FROM posts p "
                "WHERE NOT EXISTS ("
                "  SELECT 1 FROM post_reads r WHERE r.agent_name = ? AND r.post_id = p.id"
                ") ORDER BY p.id ASC",
                (agent_name,),
            ).fetchall()
            posts = [self._row_to_post(r) for r in rows]
            if mark_read and posts:
                now = utc_now_iso()
                conn.executemany(
                    "INSERT OR IGNORE INTO post_reads (agent_name, post_id, read_at) VALUES (?, ?, ?)",
                    [(agent_name, p.id, now) for p in posts],
                )
            return posts

    def read_range(
        self,
        agent_name: str,
        start: int,
        end: int,
        *,
        mark_read: bool = True,
    ) -> list[PostView]:
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM posts WHERE id >= ? AND id <= ? ORDER BY id ASC",
                (int(start), int(end)),
            ).fetchall()
            posts = [self._row_to_post(r) for r in rows]
            if mark_read and posts:
                now = utc_now_iso()
                conn.executemany(
                    "INSERT OR IGNORE INTO post_reads (agent_name, post_id, read_at) VALUES (?, ?, ?)",
                    [(agent_name, p.id, now) for p in posts],
                )
            return posts

    def list_posts(
        self,
        search: str | None = None,
        author: str | None = None,
    ) -> list[PostView]:
        if author:
            rows = self.db.query_all(
                "SELECT * FROM posts WHERE author = ? ORDER BY id ASC",
                (author,),
            )
        else:
            rows = self.db.query_all("SELECT * FROM posts ORDER BY id ASC")

        posts = [self._row_to_post(r) for r in rows]
        if search:
            needle = search.casefold()
            posts = [p for p in posts if needle in p.body.casefold()]
        return posts

    def unread_summary(self, agent_name: str) -> UnreadSummary:
        with self.db.transaction() as conn:
            latest_row = conn.execute("SELECT COALESCE(MAX(id), 0) AS latest FROM posts").fetchone()
            latest_post_id = int(latest_row["latest"]) if latest_row is not None else 0
            rows = conn.execute(
                "SELECT p.* FROM posts p "
                "WHERE NOT EXISTS ("
                "  SELECT 1 FROM post_reads r WHERE r.agent_name = ? AND r.post_id = p.id"
                ") ORDER BY p.id ASC",
                (agent_name,),
            ).fetchall()

        posts = [self._row_to_post(r) for r in rows]
        authors: list[str] = []
        seen_authors: set[str] = set()
        mentions_you_count = 0
        target = agent_name.lower()
        for post in posts:
            if post.author not in seen_authors:
                seen_authors.add(post.author)
                authors.append(post.author)
            if post.author != agent_name and (target in post.mentions or "all" in post.mentions):
                mentions_you_count += 1

        return UnreadSummary(
            count=len(posts),
            authors=authors,
            mentions_you_count=mentions_you_count,
            latest_post_id=latest_post_id,
        )

    def mark_posts_read(self, agent_name: str, post_ids: Iterable[int]) -> None:
        ids = [int(pid) for pid in post_ids]
        if not ids:
            return
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO post_reads (agent_name, post_id, read_at) VALUES (?, ?, ?)",
                [(agent_name, pid, now) for pid in ids],
            )
