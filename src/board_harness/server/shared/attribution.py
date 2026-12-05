"""Shared folder version tracking, command attribution, out-of-command polling, and diffs."""
from __future__ import annotations

import difflib
import hashlib
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path

from board_harness.core.db import Database
from board_harness.core.models import (
    SharedDiffHunk,
    SharedDiffView,
    SharedEventType,
    SharedFileContentView,
    SharedFileView,
    SharedVersionView,
    utc_now_iso,
)
from board_harness.server.shared.safety import (
    IGNORED_DIRS,
    is_ignored_path,
    normalize_rel_path,
    safe_read_bytes,
    safe_stat_entry,
    safe_walk,
)
from board_harness.server.shared.store import BlobStore


@dataclass
class _CompletedCommand:
    agent_name: str
    cmd_id: str
    start_mono: float
    end_mono: float
    path_seqs: dict[str, list[int]] = field(default_factory=dict)


def _intervals_overlap(a_start: float, a_end: float, b_start: float, b_end: float) -> bool:
    """Return True if intervals ``[a_start, a_end]`` and ``[b_start, b_end]`` overlap."""
    if a_start == a_end and b_start == b_end:
        return a_start == b_start
    if a_start == a_end:
        return b_start <= a_start <= b_end
    if b_start == b_end:
        return a_start <= b_start <= a_end
    return a_start < b_end and b_start < a_end


class SharedFolderService:
    """Tracks versions of files in `/shared` with command-window attribution."""

    def __init__(
        self,
        db: Database,
        shared_root: Path,
        store_dir: Path,
        max_file_bytes: int = 5_242_880,
        ignored_dirs: frozenset[str] = IGNORED_DIRS,
    ) -> None:
        self.db = db
        self.shared_root = Path(shared_root)
        self.store = BlobStore(store_dir)
        self.max_file_bytes = max_file_bytes
        self.ignored_dirs = frozenset(ignored_dirs)
        self._lock = threading.RLock()
        self._active_commands: dict[tuple[str, str], float] = {}
        self._completed_commands: list[_CompletedCommand] = []

    @staticmethod
    def _row_to_version(row: sqlite3.Row) -> SharedVersionView:
        return SharedVersionView(
            seq=int(row["seq"]),
            path=str(row["path"]),
            version_num=int(row["version_num"]),
            event_type=row["event_type"],
            old_path=str(row["old_path"]) if row["old_path"] is not None else None,
            blob_sha256=str(row["blob_sha256"]) if row["blob_sha256"] is not None else None,
            size_bytes=int(row["size_bytes"]),
            is_symlink=bool(row["is_symlink"]),
            symlink_target=str(row["symlink_target"]) if row["symlink_target"] is not None else None,
            author=str(row["author"]) if row["author"] is not None else None,
            ambiguous=bool(row["ambiguous"]),
            summary=str(row["summary"]),
            created_at=str(row["created_at"]),
        )

    def _latest_row_for_path(self, conn: sqlite3.Connection, path: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM shared_events WHERE path = ? ORDER BY seq DESC LIMIT 1",
            (path,),
        ).fetchone()

    def _latest_rows_all(self, conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
        rows = conn.execute(
            "SELECT e.* FROM shared_events e "
            "INNER JOIN (SELECT path, MAX(seq) AS max_seq FROM shared_events GROUP BY path) m "
            "ON e.path = m.path AND e.seq = m.max_seq"
        ).fetchall()
        return {str(r["path"]): r for r in rows}

    def _insert_event(
        self,
        conn: sqlite3.Connection,
        *,
        path: str,
        version_num: int,
        event_type: SharedEventType,
        old_path: str | None,
        blob_sha256: str | None,
        size_bytes: int,
        is_symlink: bool,
        symlink_target: str | None,
        author: str | None,
        ambiguous: bool,
        summary: str,
    ) -> SharedVersionView:
        now = utc_now_iso()
        cur = conn.execute(
            "INSERT INTO shared_events ("
            "path, version_num, event_type, old_path, blob_sha256, size_bytes, "
            "is_symlink, symlink_target, author, ambiguous, summary, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                path,
                version_num,
                event_type,
                old_path,
                blob_sha256,
                size_bytes,
                int(is_symlink),
                symlink_target,
                author,
                int(ambiguous),
                summary,
                now,
            ),
        )
        seq = int(cur.lastrowid)  # type: ignore[arg-type]
        return SharedVersionView(
            seq=seq,
            path=path,
            version_num=version_num,
            event_type=event_type,
            old_path=old_path,
            blob_sha256=blob_sha256,
            size_bytes=size_bytes,
            is_symlink=is_symlink,
            symlink_target=symlink_target,
            author=author,
            ambiguous=ambiguous,
            summary=summary,
            created_at=now,
        )

    def _has_overlapping_active_command(self, agent_name: str, end_mono: float) -> bool:
        """Return True if any peer agent currently has an active command overlapping ``end_mono``."""
        for (other_agent, _other_cmd), other_start in self._active_commands.items():
            if other_agent == agent_name:
                continue
            if other_start <= end_mono:
                return True
        return False

    def _overlapping_prior_seqs(
        self, agent_name: str, start_mono: float, end_mono: float, path: str
    ) -> list[int]:
        seqs: list[int] = []
        for rec in self._completed_commands:
            if rec.agent_name == agent_name:
                continue
            if path in rec.path_seqs and _intervals_overlap(
                rec.start_mono, rec.end_mono, start_mono, end_mono
            ):
                seqs.extend(rec.path_seqs[path])
        return seqs

    def _mark_evicted_overlaps_ambiguous(
        self, evicted: list[tuple[str, float]]
    ) -> None:
        """Retroactively mark overlapping completed-command events ambiguous when an active command is aborted."""
        if not evicted or not self._completed_commands:
            return
        retroactive_seqs: set[int] = set()
        for evicted_agent, evicted_start in evicted:
            for rec in self._completed_commands:
                if rec.agent_name == evicted_agent:
                    continue
                if _intervals_overlap(evicted_start, float("inf"), rec.start_mono, rec.end_mono):
                    for seqs in rec.path_seqs.values():
                        retroactive_seqs.update(seqs)
        if not retroactive_seqs:
            return
        placeholders = ", ".join("?" for _ in retroactive_seqs)
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE shared_events SET ambiguous = 1 WHERE seq IN ({placeholders})",
                tuple(retroactive_seqs),
            )

    def command_started(self, agent_name: str, cmd_id: str, started_mono: float) -> None:
        with self._lock:
            # Prune any orphaned prior command keys for this agent (one foreground command at a time).
            stale = [k for k in self._active_commands if k[0] == agent_name and k[1] != cmd_id]
            evicted: list[tuple[str, float]] = []
            for k in stale:
                prev_start = self._active_commands.pop(k)
                evicted.append((k[0], prev_start))
            self._active_commands[(agent_name, cmd_id)] = float(started_mono)
            if evicted:
                self._mark_evicted_overlaps_ambiguous(evicted)

    def clear_active_commands(self, agent_name: str | None = None) -> None:
        """Evict leaked active-command intervals (for one agent on crash/turn-end, or all on resume)."""
        with self._lock:
            evicted: list[tuple[str, float]] = []
            if agent_name is None:
                for (ag, _cid), start_mono in list(self._active_commands.items()):
                    evicted.append((ag, start_mono))
                self._active_commands.clear()
            else:
                stale = [k for k in self._active_commands if k[0] == agent_name]
                for k in stale:
                    start_mono = self._active_commands.pop(k)
                    evicted.append((k[0], start_mono))
            if evicted:
                self._mark_evicted_overlaps_ambiguous(evicted)

    def command_finished(
        self,
        agent_name: str,
        cmd_id: str,
        ended_mono: float,
        changed_paths: list[str],
        deleted_paths: list[str],
    ) -> list[SharedVersionView]:
        with self._lock:
            end_mono = float(ended_mono)
            start_mono = self._active_commands.pop((agent_name, cmd_id), end_mono)
            if start_mono > end_mono:
                start_mono = end_mono
            has_active_overlap = self._has_overlapping_active_command(agent_name, end_mono)

            clean_deleted: list[str] = []
            seen_del: set[str] = set()
            for raw in deleted_paths:
                if raw in seen_del:
                    continue
                if normalize_rel_path(raw) is None or is_ignored_path(raw, self.ignored_dirs):
                    continue
                seen_del.add(raw)
                clean_deleted.append(raw)

            clean_changed: list[str] = []
            seen_chg: set[str] = set()
            for raw in changed_paths:
                if raw in seen_chg:
                    continue
                if normalize_rel_path(raw) is None or is_ignored_path(raw, self.ignored_dirs):
                    continue
                seen_chg.add(raw)
                clean_changed.append(raw)

            recorded: list[SharedVersionView] = []
            cmd_record = _CompletedCommand(
                agent_name=agent_name,
                cmd_id=cmd_id,
                start_mono=start_mono,
                end_mono=end_mono,
            )

            with self.db.transaction() as conn:
                # Track deleted regular files' latest sha256 for rename detection.
                deleted_by_sha: dict[str, list[str]] = {}
                retroactive_seqs: set[int] = set()

                for rel in clean_deleted:
                    # Guard against files that grew beyond max_file_bytes (still exist on disk, not deleted).
                    stat_check = safe_stat_entry(self.shared_root, rel)
                    if (
                        stat_check is not None
                        and not stat_check.is_symlink
                        and stat_check.size > self.max_file_bytes
                    ):
                        continue
                    latest = self._latest_row_for_path(conn, rel)
                    if latest is None or latest["event_type"] == "deleted":
                        retroactive_seqs.update(
                            self._overlapping_prior_seqs(agent_name, start_mono, end_mono, rel)
                        )
                        continue
                    prior_sha = latest["blob_sha256"]
                    if not bool(latest["is_symlink"]) and prior_sha is not None:
                        deleted_by_sha.setdefault(str(prior_sha), []).append(rel)

                    overlaps = self._overlapping_prior_seqs(agent_name, start_mono, end_mono, rel)
                    is_ambig = has_active_overlap or bool(overlaps)
                    retroactive_seqs.update(overlaps)

                    ver = self._insert_event(
                        conn,
                        path=rel,
                        version_num=int(latest["version_num"]) + 1,
                        event_type="deleted",
                        old_path=None,
                        blob_sha256=None,
                        size_bytes=0,
                        is_symlink=False,
                        symlink_target=None,
                        author=agent_name,
                        ambiguous=is_ambig,
                        summary="deleted",
                    )
                    recorded.append(ver)
                    cmd_record.path_seqs.setdefault(rel, []).append(ver.seq)

                for rel in clean_changed:
                    entry = safe_stat_entry(self.shared_root, rel)
                    if entry is None:
                        continue

                    latest = self._latest_row_for_path(conn, rel)
                    is_new_or_deleted = latest is None or latest["event_type"] == "deleted"
                    next_ver = (int(latest["version_num"]) if latest is not None else 0) + 1

                    if entry.is_symlink:
                        if (
                            latest is not None
                            and not is_new_or_deleted
                            and bool(latest["is_symlink"])
                            and latest["symlink_target"] == entry.symlink_target
                        ):
                            retroactive_seqs.update(
                                self._overlapping_prior_seqs(agent_name, start_mono, end_mono, rel)
                            )
                            continue

                        overlaps = self._overlapping_prior_seqs(agent_name, start_mono, end_mono, rel)
                        is_ambig = has_active_overlap or bool(overlaps)
                        retroactive_seqs.update(overlaps)

                        ev_type: SharedEventType = "created" if is_new_or_deleted else "modified"
                        ver = self._insert_event(
                            conn,
                            path=rel,
                            version_num=next_ver,
                            event_type=ev_type,
                            old_path=None,
                            blob_sha256=None,
                            size_bytes=0,
                            is_symlink=True,
                            symlink_target=entry.symlink_target,
                            author=agent_name,
                            ambiguous=is_ambig,
                            summary=f"symlink -> {entry.symlink_target}",
                        )
                        recorded.append(ver)
                        cmd_record.path_seqs.setdefault(rel, []).append(ver.seq)
                    else:
                        if entry.size > self.max_file_bytes:
                            continue
                        data = safe_read_bytes(self.shared_root, rel, self.max_file_bytes)
                        if data is None:
                            continue
                        digest = hashlib.sha256(data).hexdigest()
                        if (
                            latest is not None
                            and not is_new_or_deleted
                            and not bool(latest["is_symlink"])
                            and latest["blob_sha256"] == digest
                        ):
                            retroactive_seqs.update(
                                self._overlapping_prior_seqs(agent_name, start_mono, end_mono, rel)
                            )
                            continue

                        self.store.put_bytes(data)

                        old_path: str | None = None
                        if is_new_or_deleted and deleted_by_sha.get(digest):
                            old_path = deleted_by_sha[digest].pop(0)
                            ev_type = "renamed"
                            summary = f"renamed from {old_path}"
                        else:
                            ev_type = "created" if is_new_or_deleted else "modified"
                            summary = ev_type

                        overlaps = self._overlapping_prior_seqs(agent_name, start_mono, end_mono, rel)
                        is_ambig = has_active_overlap or bool(overlaps)
                        retroactive_seqs.update(overlaps)

                        ver = self._insert_event(
                            conn,
                            path=rel,
                            version_num=next_ver,
                            event_type=ev_type,
                            old_path=old_path,
                            blob_sha256=digest,
                            size_bytes=len(data),
                            is_symlink=False,
                            symlink_target=None,
                            author=agent_name,
                            ambiguous=is_ambig,
                            summary=summary,
                        )
                        recorded.append(ver)
                        cmd_record.path_seqs.setdefault(rel, []).append(ver.seq)

                if retroactive_seqs:
                    placeholders = ", ".join("?" for _ in retroactive_seqs)
                    conn.execute(
                        f"UPDATE shared_events SET ambiguous = 1 WHERE seq IN ({placeholders})",
                        tuple(retroactive_seqs),
                    )

            if cmd_record.path_seqs:
                self._completed_commands.append(cmd_record)

            return recorded

    def poll_out_of_command(self) -> list[SharedVersionView]:
        """Scan `/shared` for changes written outside any running command (author=None)."""
        with self._lock:
            if self._active_commands:
                return []

            walk = safe_walk(self.shared_root, self.max_file_bytes, self.ignored_dirs)
            recorded: list[SharedVersionView] = []

            with self.db.transaction() as conn:
                latest_all = self._latest_rows_all(conn)

                # Deletions: previously live paths no longer present on disk
                for path in sorted(latest_all):
                    latest = latest_all[path]
                    if latest["event_type"] == "deleted":
                        continue
                    if path in walk:
                        continue
                    # Check whether file truly vanished (vs grew beyond max_file_bytes)
                    stat_check = safe_stat_entry(self.shared_root, path)
                    if stat_check is not None and not stat_check.is_symlink and stat_check.size > self.max_file_bytes:
                        continue
                    ver = self._insert_event(
                        conn,
                        path=path,
                        version_num=int(latest["version_num"]) + 1,
                        event_type="deleted",
                        old_path=None,
                        blob_sha256=None,
                        size_bytes=0,
                        is_symlink=False,
                        symlink_target=None,
                        author=None,
                        ambiguous=False,
                        summary="deleted",
                    )
                    recorded.append(ver)

                # Creations / modifications
                for path in sorted(walk):
                    entry = walk[path]
                    prev = latest_all.get(path)
                    is_new_or_deleted = prev is None or prev["event_type"] == "deleted"
                    next_ver = (int(prev["version_num"]) if prev is not None else 0) + 1

                    if entry.is_symlink:
                        if (
                            prev is not None
                            and not is_new_or_deleted
                            and bool(prev["is_symlink"])
                            and prev["symlink_target"] == entry.symlink_target
                        ):
                            continue
                        ev_type: SharedEventType = "created" if is_new_or_deleted else "modified"
                        ver = self._insert_event(
                            conn,
                            path=path,
                            version_num=next_ver,
                            event_type=ev_type,
                            old_path=None,
                            blob_sha256=None,
                            size_bytes=0,
                            is_symlink=True,
                            symlink_target=entry.symlink_target,
                            author=None,
                            ambiguous=False,
                            summary=f"symlink -> {entry.symlink_target}",
                        )
                        recorded.append(ver)
                    else:
                        data = safe_read_bytes(self.shared_root, path, self.max_file_bytes)
                        if data is None:
                            continue
                        digest = hashlib.sha256(data).hexdigest()
                        if (
                            prev is not None
                            and not is_new_or_deleted
                            and not bool(prev["is_symlink"])
                            and prev["blob_sha256"] == digest
                        ):
                            continue
                        self.store.put_bytes(data)
                        ev_type = "created" if is_new_or_deleted else "modified"
                        ver = self._insert_event(
                            conn,
                            path=path,
                            version_num=next_ver,
                            event_type=ev_type,
                            old_path=None,
                            blob_sha256=digest,
                            size_bytes=len(data),
                            is_symlink=False,
                            symlink_target=None,
                            author=None,
                            ambiguous=False,
                            summary=ev_type,
                        )
                        recorded.append(ver)

            return recorded

    def unseen_changes_for(
        self, agent_name: str, since_seq: int
    ) -> tuple[list[SharedVersionView], int]:
        rows = self.db.query_all(
            "SELECT * FROM shared_events WHERE seq > ? ORDER BY seq ASC",
            (int(since_seq),),
        )
        if not rows:
            return [], int(since_seq)

        new_cursor = int(rows[-1]["seq"])
        visible: list[SharedVersionView] = []
        for row in rows:
            version = self._row_to_version(row)
            if version.author == agent_name and not version.ambiguous:
                continue
            visible.append(version)
        return visible, new_cursor

    def format_status_segment(self, changes: list[SharedVersionView]) -> str:
        if not changes:
            return ""
        deduped: dict[str, SharedVersionView] = {}
        for change in changes:
            deduped[change.path] = change

        items = list(deduped.values())
        total = len(items)
        parts: list[str] = []
        for v in items[:5]:
            if v.ambiguous:
                parts.append(f"{v.path} ambiguous")
            elif v.author:
                parts.append(f"{v.path} by {v.author}")
            else:
                parts.append(v.path)
        if total > 5:
            parts.append(f"and {total - 5} more")
        return f"shared: {total} changed ({', '.join(parts)})"

    def list_files(self) -> list[SharedFileView]:
        rows = self.db.query_all(
            "SELECT e.*, counts.version_count FROM shared_events e "
            "INNER JOIN ("
            "  SELECT path, MAX(seq) AS max_seq, COUNT(*) AS version_count "
            "  FROM shared_events GROUP BY path"
            ") counts ON e.path = counts.path AND e.seq = counts.max_seq "
            "ORDER BY e.path ASC"
        )
        return [
            SharedFileView(
                path=str(r["path"]),
                version_count=int(r["version_count"]),
                latest_version=int(r["version_num"]),
                size_bytes=int(r["size_bytes"]),
                is_symlink=bool(r["is_symlink"]),
                symlink_target=str(r["symlink_target"]) if r["symlink_target"] is not None else None,
                deleted=r["event_type"] == "deleted",
                last_author=str(r["author"]) if r["author"] is not None else None,
                last_ambiguous=bool(r["ambiguous"]),
                last_updated_at=str(r["created_at"]),
            )
            for r in rows
        ]

    def get_history(self, rel_path: str) -> list[SharedVersionView]:
        if normalize_rel_path(rel_path) is None:
            raise ValueError(f"Invalid shared path: {rel_path!r}")
        rows = self.db.query_all(
            "SELECT * FROM shared_events WHERE path = ? ORDER BY seq ASC",
            (rel_path,),
        )
        return [self._row_to_version(r) for r in rows]

    def get_file_content(
        self, rel_path: str, version: int | None = None
    ) -> SharedFileContentView:
        if normalize_rel_path(rel_path) is None:
            raise ValueError(f"Invalid shared path: {rel_path!r}")
        if version is not None:
            if version < 1:
                raise ValueError("Version number must be >= 1.")
            row = self.db.query_one(
                "SELECT * FROM shared_events WHERE path = ? AND version_num = ?",
                (rel_path, int(version)),
            )
        else:
            row = self.db.query_one(
                "SELECT * FROM shared_events WHERE path = ? ORDER BY version_num DESC LIMIT 1",
                (rel_path,),
            )
        if row is None:
            raise FileNotFoundError(f"Shared file {rel_path!r} (version={version}) not found.")

        is_symlink = bool(row["is_symlink"])
        deleted = row["event_type"] == "deleted"
        author = str(row["author"]) if row["author"] is not None else None
        ambiguous = bool(row["ambiguous"])
        created_at = str(row["created_at"])
        ver_num = int(row["version_num"])

        if is_symlink:
            return SharedFileContentView(
                path=rel_path,
                version_num=ver_num,
                is_symlink=True,
                symlink_target=str(row["symlink_target"]) if row["symlink_target"] is not None else None,
                deleted=False,
                is_binary=False,
                content=None,
                size_bytes=0,
                author=author,
                ambiguous=ambiguous,
                created_at=created_at,
            )

        if deleted or row["blob_sha256"] is None:
            return SharedFileContentView(
                path=rel_path,
                version_num=ver_num,
                is_symlink=False,
                symlink_target=None,
                deleted=True,
                is_binary=False,
                content=None,
                size_bytes=0,
                author=author,
                ambiguous=ambiguous,
                created_at=created_at,
            )

        raw = self.store.get_bytes(str(row["blob_sha256"]))
        if b"\x00" in raw:
            return SharedFileContentView(
                path=rel_path,
                version_num=ver_num,
                is_symlink=False,
                symlink_target=None,
                deleted=False,
                is_binary=True,
                content=None,
                size_bytes=len(raw),
                author=author,
                ambiguous=ambiguous,
                created_at=created_at,
            )

        return SharedFileContentView(
            path=rel_path,
            version_num=ver_num,
            is_symlink=False,
            symlink_target=None,
            deleted=False,
            is_binary=False,
            content=raw.decode("utf-8", errors="replace"),
            size_bytes=len(raw),
            author=author,
            ambiguous=ambiguous,
            created_at=created_at,
        )

    def get_diff(self, rel_path: str, from_version: int, to_version: int) -> SharedDiffView:
        if normalize_rel_path(rel_path) is None:
            raise ValueError(f"Invalid shared path: {rel_path!r}")
        if from_version < 1 or to_version < 1:
            raise ValueError("Version numbers must be >= 1.")

        from_row = self.db.query_one(
            "SELECT * FROM shared_events WHERE path = ? AND version_num = ?",
            (rel_path, int(from_version)),
        )
        to_row = self.db.query_one(
            "SELECT * FROM shared_events WHERE path = ? AND version_num = ?",
            (rel_path, int(to_version)),
        )
        if from_row is None or to_row is None:
            raise FileNotFoundError(
                f"Version not found for {rel_path!r} ({from_version} -> {to_version})."
            )

        to_author = str(to_row["author"]) if to_row["author"] is not None else None
        to_ambiguous = bool(to_row["ambiguous"])

        def _bytes_for(row: sqlite3.Row) -> bytes:
            if row["event_type"] == "deleted" or row["blob_sha256"] is None:
                return b""
            return self.store.get_bytes(str(row["blob_sha256"]))

        from_bytes = _bytes_for(from_row)
        to_bytes = _bytes_for(to_row)

        if b"\x00" in from_bytes or b"\x00" in to_bytes:
            return SharedDiffView(
                path=rel_path,
                from_version=int(from_version),
                to_version=int(to_version),
                summary="binary content differs" if from_bytes != to_bytes else "binary unchanged",
                author=to_author,
                ambiguous=to_ambiguous,
                unified_diff="",
                hunks=[],
            )

        from_lines = from_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
        to_lines = to_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)

        unified = "".join(
            difflib.unified_diff(
                from_lines,
                to_lines,
                fromfile=f"{rel_path}@v{from_version}",
                tofile=f"{rel_path}@v{to_version}",
            )
        )

        hunks: list[SharedDiffHunk] = []
        added_count = 0
        removed_count = 0
        matcher = difflib.SequenceMatcher(None, from_lines, to_lines)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                chunk = to_lines[j1:j2]
                hunks.append(
                    SharedDiffHunk(
                        kind="unchanged",
                        text="".join(chunk),
                        line_count=len(chunk),
                    )
                )
            elif tag == "insert":
                chunk = to_lines[j1:j2]
                added_count += len(chunk)
                hunks.append(
                    SharedDiffHunk(
                        kind="added",
                        text="".join(chunk),
                        line_count=len(chunk),
                    )
                )
            elif tag == "delete":
                chunk = from_lines[i1:i2]
                removed_count += len(chunk)
                hunks.append(
                    SharedDiffHunk(
                        kind="removed",
                        text="".join(chunk),
                        line_count=len(chunk),
                    )
                )
            elif tag == "replace":
                old_chunk = from_lines[i1:i2]
                new_chunk = to_lines[j1:j2]
                removed_count += len(old_chunk)
                added_count += len(new_chunk)
                hunks.append(
                    SharedDiffHunk(
                        kind="changed",
                        text="".join(new_chunk),
                        line_count=len(new_chunk),
                    )
                )

        summary = f"+{added_count} -{removed_count}"
        return SharedDiffView(
            path=rel_path,
            from_version=int(from_version),
            to_version=int(to_version),
            summary=summary,
            author=to_author,
            ambiguous=to_ambiguous,
            unified_diff=unified,
            hunks=hunks,
        )
