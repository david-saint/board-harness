"""Shared folder: version history, command attribution, out-of-command discovery, ignore rules, symlink
safety, the status-line segment, ``get_diff`` and the content-addressed ``BlobStore``.

Contract: ``contracts/API_CONTRACTS.md`` (``server.shared.{safety,store,attribution}``) and SPEC.md
"Shared folder".  Layout used by every test (see ``conftest.py``)::

    <tmp>/session/state.db      <- the real SQLite file; a relative symlink escaping /shared can reach it
    <tmp>/session/shared/       <- the agents' /shared mount
    <tmp>/session/store/        <- BlobStore directory (outside the mount)

The wrapper's pre/post ``(mtime_ns, size)`` diff is simulated with ``run_shared_command``: files are really
written to ``shared/`` and the changed / deleted paths are reported exactly as the wrapper would.
"""
from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sc_support import Harness, put_file, run_shared_command, sha256_hex

from board_harness.core.config import HarnessConfig
from board_harness.core.models import SharedVersionView

# isort: split
from board_harness.server.shared.attribution import SharedFolderService
from board_harness.server.shared.safety import IGNORED_DIRS, safe_read_bytes, safe_walk
from board_harness.server.shared.store import BlobStore

MIB5 = 5 * 1024 * 1024
SECRET = b"TOP-SECRET-OUTSIDE-SHARED-0xC0FFEE"
SQLITE_MAGIC = b"SQLite format 3"
ISO_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")


# --------------------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------------------
def history(h: Harness, path: str) -> list[sqlite3.Row]:
    return h.db.query_all("SELECT * FROM shared_events WHERE path = ? ORDER BY seq", (path,))


def all_events(h: Harness) -> list[sqlite3.Row]:
    return h.db.query_all("SELECT * FROM shared_events ORDER BY seq")


def stored_files(store_dir: Path) -> list[Path]:
    return [p for p in store_dir.rglob("*") if p.is_file()]


def store_contains(store_dir: Path, needle: bytes) -> bool:
    return any(needle in p.read_bytes() for p in stored_files(store_dir))


def by_path(versions: list[SharedVersionView]) -> dict[str, SharedVersionView]:
    return {v.path: v for v in versions}


def make_outside(h: Harness) -> tuple[Path, Path]:
    """Create ``session/secret.txt`` and ``session/outside/inner.txt`` (both outside the shared mount)."""
    secret = h.session_dir / "secret.txt"
    secret.write_bytes(SECRET)
    outside = h.session_dir / "outside"
    outside.mkdir()
    (outside / "inner.txt").write_bytes(SECRET)
    return secret, outside


def version(
    path: str,
    author: str | None = None,
    *,
    ambiguous: bool = False,
    seq: int = 1,
    event: str = "modified",
) -> SharedVersionView:
    return SharedVersionView(
        seq=seq,
        path=path,
        version_num=1,
        event_type=event,
        author=author,
        ambiguous=ambiguous,
        created_at="2026-12-05T10:00:00.000Z",
    )


def call_with_timeout(fn: Callable[..., Any], *args: Any, timeout: float = 5.0) -> tuple[bool, dict[str, Any]]:
    """Run ``fn`` on a daemon thread; return ``(finished, {"value"|"error": ...})``."""
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = fn(*args)
        except BaseException as exc:  # pragma: no cover - only on failure
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    return (not thread.is_alive()), box


def fail_hung_on_fifo(fifo: Path, message: str) -> None:
    """Unblock a reader stuck opening ``fifo`` (so the process can exit) and fail the test."""
    with contextlib.suppress(OSError):
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
    pytest.fail(message)


# ==================================================================================================
# BlobStore
# ==================================================================================================
class TestBlobStore:
    def test_put_returns_the_sha256_and_get_returns_the_exact_bytes(self, tmp_path: Path) -> None:
        store = BlobStore(tmp_path / "blobs")
        data = b"\x00\xff binary \x80 payload\r\n"
        digest = store.put_bytes(data)
        assert digest == sha256_hex(data)
        assert re.fullmatch(r"[0-9a-f]{64}", digest)
        assert store.get_bytes(digest) == data

    def test_empty_content_is_a_valid_blob(self, tmp_path: Path) -> None:
        store = BlobStore(tmp_path / "blobs")
        digest = store.put_bytes(b"")
        assert digest == sha256_hex(b"")
        assert store.get_bytes(digest) == b""

    def test_identical_content_is_stored_once(self, tmp_path: Path) -> None:
        store_dir = tmp_path / "blobs"
        store = BlobStore(store_dir)
        assert store.put_bytes(b"same") == store.put_bytes(b"same")
        assert len(stored_files(store_dir)) == 1
        store.put_bytes(b"different")
        assert len(stored_files(store_dir)) == 2

    def test_blobs_survive_a_new_store_instance_on_the_same_directory(self, tmp_path: Path) -> None:
        digest = BlobStore(tmp_path / "blobs").put_bytes(b"persisted")
        assert BlobStore(tmp_path / "blobs").get_bytes(digest) == b"persisted"

    def test_large_blobs_roundtrip(self, tmp_path: Path) -> None:
        store = BlobStore(tmp_path / "blobs")
        data = os.urandom(1024) * 6000  # ~6 MB
        assert store.get_bytes(store.put_bytes(data)) == data

    def test_unknown_digest_is_an_error_not_empty_bytes(self, tmp_path: Path) -> None:
        store = BlobStore(tmp_path / "blobs")
        with pytest.raises((LookupError, FileNotFoundError)):
            store.get_bytes("0" * 64)

    @pytest.mark.parametrize("digest", ["../../state.db", "..", "/etc/passwd", "a/../../b", ""])
    def test_digests_cannot_escape_the_store_directory(self, tmp_path: Path, digest: str) -> None:
        (tmp_path / "state.db").write_bytes(SQLITE_MAGIC)
        store = BlobStore(tmp_path / "blobs")
        store.put_bytes(b"x")
        with pytest.raises((LookupError, FileNotFoundError, ValueError)):
            store.get_bytes(digest)


# ==================================================================================================
# constants and low-level safe_* helpers
# ==================================================================================================
def test_ignored_dirs_are_exactly_the_documented_set_and_match_the_config_default() -> None:
    assert frozenset({".git", "node_modules", ".venv", "__pycache__", "target", "dist", "build"}) == IGNORED_DIRS
    assert set(HarnessConfig().ignored_dirs) == set(IGNORED_DIRS)
    assert HarnessConfig().max_shared_file_bytes == MIB5


class TestSafeWalk:
    def test_lists_regular_files_with_posix_relative_paths_and_stat_fields(self, h: Harness) -> None:
        put_file(h.shared_root, "top.txt", "12345")
        put_file(h.shared_root, "docs/notes/a b.md", "hello")
        walk = safe_walk(h.shared_root, MIB5)
        assert set(walk) == {"top.txt", "docs/notes/a b.md"}
        entry = walk["top.txt"]
        assert entry.size == 5
        assert entry.mtime_ns == (h.shared_root / "top.txt").stat().st_mtime_ns
        assert entry.is_symlink is False
        assert entry.symlink_target is None

    def test_skips_ignored_directories_at_every_depth_and_oversize_files(self, h: Harness) -> None:
        put_file(h.shared_root, "keep.txt", "k")
        for d in IGNORED_DIRS:
            put_file(h.shared_root, f"{d}/x.txt", "x")
            put_file(h.shared_root, f"pkg/{d}/deep/x.txt", "x")
        put_file(h.shared_root, "exact.bin", b"a" * 100)
        put_file(h.shared_root, "too_big.bin", b"a" * 101)
        assert set(safe_walk(h.shared_root, 100)) == {"keep.txt", "exact.bin"}

    def test_symlinks_are_listed_as_link_targets_and_never_followed(self, h: Harness) -> None:
        secret, outside = make_outside(h)
        root = h.shared_root
        put_file(root, "ok.txt", "fine")
        put_file(root, "real_dir/real.txt", "inside")
        (root / "sub").mkdir()
        links = {
            "abs_link": "/etc/passwd" if Path("/etc/passwd").exists() else str(secret),
            "rel_link": "../secret.txt",
            "sub/db_link": "../../state.db",
            "traversal_link": "../../../../../../../../etc/hosts",
            "broken": "does/not/exist",
            "dir_link": "../outside",
            "alias_dir": "real_dir",
            "loop": "loop",
            "self_dir": ".",
        }
        for name, target in links.items():
            os.symlink(target, root / name)

        walk = safe_walk(root, MIB5)
        assert set(walk) == {"ok.txt", "real_dir/real.txt", *links}
        for name, target in links.items():
            entry = walk[name]
            assert entry.is_symlink is True
            assert entry.symlink_target == target == os.readlink(root / name)
        assert not any(key.startswith(("dir_link/", "alias_dir/", "self_dir/")) for key in walk)
        assert (outside / "inner.txt").read_bytes() == SECRET  # untouched

    def test_special_files_such_as_fifos_are_skipped_and_never_block_the_walk(self, h: Harness) -> None:
        put_file(h.shared_root, "ok.txt", "x")
        fifo = h.shared_root / "pipe"
        os.mkfifo(fifo)
        finished, box = call_with_timeout(safe_walk, h.shared_root, MIB5)
        if not finished:
            fail_hung_on_fifo(fifo, "safe_walk hung on a FIFO")
        assert "error" not in box
        assert "ok.txt" in box["value"]
        assert box["value"]["ok.txt"].is_symlink is False


class TestSafeReadBytes:
    def test_reads_regular_files_up_to_the_limit(self, h: Harness) -> None:
        put_file(h.shared_root, "a/b.txt", b"payload")
        assert safe_read_bytes(h.shared_root, "a/b.txt", 1024) == b"payload"
        assert safe_read_bytes(h.shared_root, "a/b.txt", 7) == b"payload"  # exactly at the limit
        assert safe_read_bytes(h.shared_root, "a/b.txt", 6) is None  # one byte over

    @pytest.mark.parametrize(
        "rel",
        [
            "missing.txt",
            "a",  # a directory
            "",
            ".",
            "../secret.txt",
            "a/../../secret.txt",
            "../../../../../../etc/passwd",
            "/etc/passwd",
            "bad\x00name",
        ],
    )
    def test_anything_that_is_not_a_regular_file_inside_the_root_is_none(self, h: Harness, rel: str) -> None:
        make_outside(h)
        put_file(h.shared_root, "a/b.txt", b"payload")
        assert safe_read_bytes(h.shared_root, rel, 1024) is None

    def test_symlinks_are_never_dereferenced_even_through_a_parent_directory(self, h: Harness) -> None:
        secret, outside = make_outside(h)
        root = h.shared_root
        put_file(root, "real/inner.txt", b"inside")
        os.symlink("../secret.txt", root / "rel_link")
        os.symlink(str(secret), root / "abs_link")
        os.symlink("nowhere", root / "broken")
        os.symlink("../outside", root / "dir_link")
        os.symlink("real", root / "alias_dir")
        os.symlink("../../state.db", root / "db_link")
        for rel in ("rel_link", "abs_link", "broken", "dir_link", "dir_link/inner.txt", "alias_dir/inner.txt", "db_link"):
            assert safe_read_bytes(root, rel, 1024 * 1024) is None, rel
        assert safe_read_bytes(root, "real/inner.txt", 1024) == b"inside"

    def test_fifos_return_none_without_blocking(self, h: Harness) -> None:
        fifo = h.shared_root / "pipe"
        os.mkfifo(fifo)
        finished, box = call_with_timeout(safe_read_bytes, h.shared_root, "pipe", 1024)
        if not finished:
            fail_hung_on_fifo(fifo, "safe_read_bytes hung on a FIFO")
        assert box.get("value") is None
        assert "error" not in box


# ==================================================================================================
# Version history for a single agent's commands
# ==================================================================================================
class TestVersionHistory:
    def test_a_created_file_is_recorded_with_its_author_and_recoverable(self, h: Harness) -> None:
        (v,) = run_shared_command(
            h.shared, h.shared_root, "heron", "c1", start=1.0, end=2.0, write={"plan.md": "v1"}
        )
        assert (v.path, v.version_num, v.event_type) == ("plan.md", 1, "created")
        assert v.author == "heron"
        assert v.ambiguous is False
        assert v.size_bytes == 2
        assert v.blob_sha256 == sha256_hex(b"v1")
        assert v.is_symlink is False and v.symlink_target is None
        assert v.seq >= 1
        assert isinstance(v.summary, str)
        assert ISO_Z.match(v.created_at)
        assert BlobStore(h.store_dir).get_bytes(v.blob_sha256) == b"v1"

    def test_an_edit_adds_version_two_and_version_one_stays_recoverable_byte_for_byte(self, h: Harness) -> None:
        first = run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"a.bin": b"\x00\x01v1"})
        second = run_shared_command(h.shared, h.shared_root, "heron", "c2", start=3, end=4, write={"a.bin": b"\xff\xfev2!"})
        assert [(v.version_num, v.event_type) for v in (*first, *second)] == [(1, "created"), (2, "modified")]
        assert second[0].seq > first[0].seq
        store = BlobStore(h.store_dir)
        assert store.get_bytes(first[0].blob_sha256) == b"\x00\x01v1"
        assert store.get_bytes(second[0].blob_sha256) == b"\xff\xfev2!"
        assert [(r["version_num"], r["event_type"]) for r in history(h, "a.bin")] == [(1, "created"), (2, "modified")]

    def test_two_saves_inside_one_command_keep_only_the_last(self, h: Harness) -> None:
        h.shared.command_started("heron", "c1", 1.0)
        put_file(h.shared_root, "plan.md", "draft number one")
        put_file(h.shared_root, "plan.md", "draft number two")
        versions = h.shared.command_finished("heron", "c1", 2.0, ["plan.md"], [])
        assert [(v.version_num, v.blob_sha256) for v in versions] == [(1, sha256_hex(b"draft number two"))]
        assert not store_contains(h.store_dir, b"draft number one")
        assert len(history(h, "plan.md")) == 1

    def test_deletions_are_recorded_and_earlier_versions_survive_them(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"tmp.txt": "precious"})
        (gone,) = run_shared_command(h.shared, h.shared_root, "heron", "c2", start=3, end=4, remove=("tmp.txt",))
        assert (gone.path, gone.version_num, gone.event_type) == ("tmp.txt", 2, "deleted")
        assert gone.blob_sha256 is None
        assert gone.size_bytes == 0
        assert gone.author == "heron"
        assert not (h.shared_root / "tmp.txt").exists()
        assert [r["event_type"] for r in history(h, "tmp.txt")] == ["created", "deleted"]
        assert BlobStore(h.store_dir).get_bytes(sha256_hex(b"precious")) == b"precious"

    def test_recreating_a_deleted_file_continues_the_numbering(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"x.txt": "one"})
        run_shared_command(h.shared, h.shared_root, "heron", "c2", start=3, end=4, remove=("x.txt",))
        (again,) = run_shared_command(h.shared, h.shared_root, "cedar", "c3", start=5, end=6, write={"x.txt": "two"})
        assert (again.version_num, again.author) == (3, "cedar")
        assert again.event_type in ("created", "modified")

    def test_a_rename_is_a_delete_plus_create_with_identical_content(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"draft.md": "hello"})
        h.shared.command_started("heron", "c2", 3.0)
        os.rename(h.shared_root / "draft.md", h.shared_root / "final.md")
        versions = h.shared.command_finished("heron", "c2", 4.0, ["final.md"], ["draft.md"])
        renamed = [v for v in versions if v.event_type == "renamed"]
        assert len(renamed) == 1
        assert (renamed[0].path, renamed[0].old_path) == ("final.md", "draft.md")
        assert renamed[0].blob_sha256 == sha256_hex(b"hello")
        assert renamed[0].author == "heron"
        assert [r["event_type"] for r in history(h, "draft.md")] == ["created", "deleted"]
        assert [(r["event_type"], r["old_path"]) for r in history(h, "final.md")] == [("renamed", "draft.md")]
        assert BlobStore(h.store_dir).get_bytes(renamed[0].blob_sha256) == b"hello"  # no copy needed, same blob

    def test_a_copy_is_not_a_rename(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"a.txt": "same"})
        (v,) = run_shared_command(h.shared, h.shared_root, "heron", "c2", start=3, end=4, write={"copy.txt": "same"})
        assert (v.event_type, v.old_path) == ("created", None)
        assert [r["event_type"] for r in history(h, "a.txt")] == ["created"]

    def test_moving_and_editing_in_one_command_is_a_delete_plus_a_create(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"old.md": "hello"})
        h.shared.command_started("heron", "c2", 3.0)
        os.rename(h.shared_root / "old.md", h.shared_root / "new.md")
        put_file(h.shared_root, "new.md", "hello, edited")
        versions = h.shared.command_finished("heron", "c2", 4.0, ["new.md"], ["old.md"])
        assert [v.event_type for v in versions if v.path == "new.md"] == ["created"]
        assert [r["event_type"] for r in history(h, "old.md")] == ["created", "deleted"]

    def test_rewriting_identical_bytes_is_not_a_change(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"x.txt": "stable"})
        again = run_shared_command(h.shared, h.shared_root, "heron", "c2", start=3, end=4, write={"x.txt": "stable"})
        assert again == []
        assert len(history(h, "x.txt")) == 1

    def test_a_new_empty_file_is_a_real_change(self, h: Harness) -> None:
        (v,) = run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"empty.txt": b""})
        assert (v.event_type, v.size_bytes, v.blob_sha256) == ("created", 0, sha256_hex(b""))

    def test_paths_with_directories_spaces_and_unicode_are_kept_verbatim(self, h: Harness) -> None:
        names = ["docs/notes/a b.md", "résumé.md", "中文/文件.txt"]
        versions = run_shared_command(
            h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={n: n for n in names}
        )
        assert sorted(v.path for v in versions) == sorted(names)

    def test_version_numbers_are_per_path_and_seq_is_global_and_increasing(self, h: Harness) -> None:
        a1 = run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"a.txt": "1"})
        b1 = run_shared_command(h.shared, h.shared_root, "heron", "c2", start=3, end=4, write={"b.txt": "1"})
        a2 = run_shared_command(h.shared, h.shared_root, "heron", "c3", start=5, end=6, write={"a.txt": "2"})
        assert [v.version_num for v in (*a1, *b1, *a2)] == [1, 1, 2]
        seqs = [v.seq for v in (*a1, *b1, *a2)]
        assert seqs == sorted(seqs) and len(set(seqs)) == 3

    def test_a_command_that_changed_nothing_records_nothing(self, h: Harness) -> None:
        h.shared.command_started("heron", "c1", 1.0)
        assert h.shared.command_finished("heron", "c1", 2.0, [], []) == []
        assert all_events(h) == []

    def test_reports_about_files_that_vanished_or_never_existed_do_not_crash(self, h: Harness) -> None:
        h.shared.command_started("heron", "c1", 1.0)
        assert h.shared.command_finished("heron", "c1", 2.0, ["ghost.tmp"], ["never-versioned.txt"]) == []
        assert all_events(h) == []

    def test_a_reported_directory_is_not_a_file(self, h: Harness) -> None:
        (h.shared_root / "somedir").mkdir()
        h.shared.command_started("heron", "c1", 1.0)
        assert h.shared.command_finished("heron", "c1", 2.0, ["somedir"], []) == []

    def test_a_command_the_server_never_saw_start_is_still_recorded(self, h: Harness) -> None:
        """After a server restart the wrapper can finish a command whose start was lost."""
        put_file(h.shared_root, "x.txt", "data")
        (v,) = h.shared.command_finished("heron", "from-before-the-restart", 9.0, ["x.txt"], [])
        assert (v.author, v.ambiguous) == ("heron", False)

    def test_history_numbering_and_detection_survive_a_new_service_instance(
        self, h: Harness, make_shared: Callable[..., SharedFolderService]
    ) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"plan.md": "v1"})
        run_shared_command(h.shared, h.shared_root, "heron", "c2", start=3, end=4, write={"plan.md": "v2"})
        again = make_shared()
        assert again.poll_out_of_command() == []  # nothing changed while the "server" was away
        put_file(h.shared_root, "plan.md", "v3 typed on the Mac")
        out = again.poll_out_of_command()
        assert [(v.path, v.version_num, v.event_type, v.author) for v in out] == [("plan.md", 3, "modified", None)]

    def test_concurrent_commands_never_lose_or_duplicate_versions(self, h: Harness) -> None:
        errors: list[BaseException] = []

        def worker(agent: str, k: int) -> None:
            try:
                for i in range(10):
                    run_shared_command(
                        h.shared, h.shared_root, agent, f"{agent}-{i}", start=1000.0 + k * 100 + i * 10, end=1000.0 + k * 100 + i * 10 + 1,
                        write={f"{agent}/f{i}.txt": f"{agent} {i}"},
                    )
            except BaseException as exc:  # pragma: no cover - only on failure
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(a, k)) for k, a in enumerate(("heron", "cedar", "flint"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert errors == []
        events = all_events(h)
        assert len(events) == 30
        assert len({r["seq"] for r in events}) == 30
        assert {r["version_num"] for r in events} == {1}
        assert {r["author"] for r in events} == {"heron", "cedar", "flint"}


# ==================================================================================================
# Attribution: overlapping command intervals
# ==================================================================================================
class TestAttribution:
    def test_non_overlapping_commands_touching_the_same_path_get_exact_sequential_authors(self, h: Harness) -> None:
        first = run_shared_command(h.shared, h.shared_root, "heron", "c1", start=10.0, end=15.0, write={"a.txt": "heron"})
        second = run_shared_command(h.shared, h.shared_root, "cedar", "c2", start=16.0, end=20.0, write={"a.txt": "cedar"})
        assert (first[0].author, first[0].ambiguous) == ("heron", False)
        assert (second[0].author, second[0].ambiguous, second[0].version_num) == ("cedar", False, 2)
        assert [(r["author"], r["ambiguous"]) for r in history(h, "a.txt")] == [("heron", 0), ("cedar", 0)]

    def test_overlapping_commands_touching_the_same_path_are_ambiguous(self, h: Harness) -> None:
        h.shared.command_started("heron", "c1", 10.0)
        h.shared.command_started("cedar", "c2", 12.0)
        put_file(h.shared_root, "shared.txt", "heron wrote this")
        (first,) = h.shared.command_finished("heron", "c1", 15.0, ["shared.txt"], [])
        assert first.ambiguous is True
        put_file(h.shared_root, "shared.txt", "cedar wrote this")
        (second,) = h.shared.command_finished("cedar", "c2", 18.0, ["shared.txt"], [])
        assert second.ambiguous is True
        assert [r["ambiguous"] for r in history(h, "shared.txt")] == [1, 1]  # neither claim can be trusted

    def test_the_overlap_rule_is_symmetric_whichever_command_reports_first(self, h: Harness) -> None:
        h.shared.command_started("heron", "c1", 10.0)
        h.shared.command_started("cedar", "c2", 12.0)
        put_file(h.shared_root, "shared.txt", "one")
        (early,) = h.shared.command_finished("cedar", "c2", 14.0, ["shared.txt"], [])
        assert early.ambiguous is True
        put_file(h.shared_root, "shared.txt", "two")
        (late,) = h.shared.command_finished("heron", "c1", 16.0, ["shared.txt"], [])
        assert late.ambiguous is True
        assert [r["ambiguous"] for r in history(h, "shared.txt")] == [1, 1]

    def test_non_overlapping_commands_touching_different_paths_stay_exact(self, h: Harness) -> None:
        (x,) = run_shared_command(h.shared, h.shared_root, "heron", "c1", start=10.0, end=15.0, write={"x.txt": "heron's file"})
        (y,) = run_shared_command(h.shared, h.shared_root, "cedar", "c2", start=16.0, end=20.0, write={"y.txt": "cedar's file"})
        assert (x.author, x.ambiguous) == ("heron", False)
        assert (y.author, y.ambiguous) == ("cedar", False)
        assert [r["ambiguous"] for r in all_events(h)] == [0, 0]

        # Even if a peer's later command starts before the earlier command's finish arrives,
        # strictly non-overlapping intervals (other_start > ended_mono) stay exact.
        h.shared.command_started("heron", "c3", 30.0)
        h.shared.command_started("cedar", "c4", 36.0)
        put_file(h.shared_root, "z.txt", "heron only")
        (z,) = h.shared.command_finished("heron", "c3", 35.0, ["z.txt"], [])
        assert (z.author, z.ambiguous) == ("heron", False)
        h.shared.command_finished("cedar", "c4", 38.0, [], [])

    def test_command_finishing_while_peer_command_is_active_is_marked_ambiguous_immediately(
        self, h: Harness
    ) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c0", start=1.0, end=2.0, write={"old.txt": "base"})
        h.shared.command_started("heron", "c1", 10.0)
        h.shared.command_started("cedar", "c2", 12.0)
        put_file(h.shared_root, "x.txt", "written during overlap")
        os.symlink("x.txt", h.shared_root / "link.txt")
        (h.shared_root / "old.txt").unlink()
        versions = by_path(h.shared.command_finished("heron", "c1", 15.0, ["x.txt", "link.txt"], ["old.txt"]))
        # While cedar's overlapping command is still active, heron's whole-tree diff cannot rule out cedar.
        assert (versions["x.txt"].author, versions["x.txt"].ambiguous) == ("heron", True)
        assert (versions["link.txt"].author, versions["link.txt"].ambiguous) == ("heron", True)
        assert (versions["old.txt"].author, versions["old.txt"].ambiguous) == ("heron", True)
        # Once heron is done, cedar finishing with a distinct path that heron never touched stays exact.
        put_file(h.shared_root, "y.txt", "cedar's file")
        (y,) = h.shared.command_finished("cedar", "c2", 18.0, ["y.txt"], [])
        assert (y.author, y.ambiguous) == ("cedar", False)
        assert [r["ambiguous"] for r in all_events(h)] == [0, 1, 1, 1, 0]

    def test_a_deletion_overlapping_an_edit_of_the_same_path_is_ambiguous(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c0", start=1, end=2, write={"f.txt": "base"})
        h.shared.command_started("heron", "c1", 10.0)
        h.shared.command_started("cedar", "c2", 12.0)
        (h.shared_root / "f.txt").unlink()
        h.shared.command_finished("heron", "c1", 15.0, [], ["f.txt"])
        put_file(h.shared_root, "f.txt", "cedar recreated it")
        (late,) = h.shared.command_finished("cedar", "c2", 18.0, ["f.txt"], [])
        assert late.ambiguous is True

    def test_the_status_line_never_names_an_author_for_an_ambiguous_change(self, h: Harness) -> None:
        h.shared.command_started("heron", "c1", 10.0)
        h.shared.command_started("cedar", "c2", 12.0)
        put_file(h.shared_root, "shared.txt", "a")
        h.shared.command_finished("heron", "c1", 15.0, ["shared.txt"], [])
        put_file(h.shared_root, "shared.txt", "b")
        h.shared.command_finished("cedar", "c2", 18.0, ["shared.txt"], [])
        changes, _ = h.shared.unseen_changes_for("flint", 0)
        segment = h.shared.format_status_segment(changes)
        assert segment.startswith("shared: 1 changed (shared.txt")
        assert "ambiguous" in segment
        assert " by " not in segment


# ==================================================================================================
# Out-of-command edits (Mac drops, detached background jobs)
# ==================================================================================================
class TestOutOfCommandChanges:
    def test_a_dropped_file_is_recorded_without_an_author_and_never_credited_to_user(self, h: Harness) -> None:
        put_file(h.shared_root, "drop.csv", "a,b\n1,2\n")
        (v,) = h.shared.poll_out_of_command()
        assert (v.path, v.event_type, v.version_num) == ("drop.csv", "created", 1)
        assert v.author is None
        assert v.ambiguous is False
        assert v.blob_sha256 == sha256_hex(b"a,b\n1,2\n")
        assert BlobStore(h.store_dir).get_bytes(v.blob_sha256) == b"a,b\n1,2\n"
        assert h.shared.poll_out_of_command() == []  # no duplicate on the next tick

    def test_edits_and_deletions_outside_any_command_are_recorded_without_an_author(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"plan.md": "v1", "old.txt": "x"})
        put_file(h.shared_root, "plan.md", "v2 edited on the Mac")
        (h.shared_root / "old.txt").unlink()
        got = by_path(h.shared.poll_out_of_command())
        assert (got["plan.md"].event_type, got["plan.md"].version_num, got["plan.md"].author) == ("modified", 2, None)
        assert (got["old.txt"].event_type, got["old.txt"].author) == ("deleted", None)
        assert all(v.ambiguous is False for v in got.values())

    def test_a_detached_background_job_writing_after_the_command_ended_has_no_author(self, h: Harness) -> None:
        h.shared.command_started("heron", "c1", 1.0)
        h.shared.command_finished("heron", "c1", 2.0, [], [])  # `nohup build.sh &` returned immediately
        put_file(h.shared_root, "build.log", "compiling...")
        (v,) = h.shared.poll_out_of_command()
        assert v.author is None
        assert v.ambiguous is False

    def test_files_already_recorded_by_a_command_are_not_recorded_again_by_the_poller(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"plan.md": "v1", "sub/n.txt": "n"})
        assert h.shared.poll_out_of_command() == []
        assert len(all_events(h)) == 2

    def test_the_poller_does_not_steal_a_running_commands_writes(self, h: Harness) -> None:
        h.shared.command_started("heron", "c1", 10.0)
        put_file(h.shared_root, "out.txt", "written by the running command")
        assert h.shared.poll_out_of_command() == []  # a command is in flight: attribution is deferred to its report
        (v,) = h.shared.command_finished("heron", "c1", 12.0, ["out.txt"], [])
        assert v.author == "heron"
        assert h.shared.poll_out_of_command() == []
        assert len(all_events(h)) == 1

    def test_touching_a_file_without_changing_its_bytes_records_nothing(self, h: Harness) -> None:
        put_file(h.shared_root, "x.txt", "same")
        h.shared.poll_out_of_command()
        put_file(h.shared_root, "x.txt", "same")
        assert h.shared.poll_out_of_command() == []

    def test_ignored_and_oversize_files_are_invisible_to_the_poller(self, h: Harness, make_shared: Callable[..., SharedFolderService]) -> None:
        small = make_shared(max_file_bytes=64)
        for d in IGNORED_DIRS:
            put_file(h.shared_root, f"{d}/x.txt", "x")
            put_file(h.shared_root, f"src/{d}/x.txt", "x")
        put_file(h.shared_root, "big.bin", b"b" * 65)
        put_file(h.shared_root, "fits.bin", b"b" * 64)
        assert [v.path for v in small.poll_out_of_command()] == ["fits.bin"]


# ==================================================================================================
# Ignored directories and the size cap
# ==================================================================================================
IGNORED_PATH_TEMPLATES = ["{d}/x.txt", "pkg/{d}/x.txt", "a/b/c/{d}/deep/er/x.txt", "{d}/{d}/x.txt"]


class TestIgnoreRulesAndSizeCap:
    @pytest.mark.parametrize("directory", sorted(IGNORED_DIRS))
    @pytest.mark.parametrize("template", IGNORED_PATH_TEMPLATES)
    def test_files_below_ignored_directories_get_no_versions_even_when_a_command_reports_them(
        self, h: Harness, directory: str, template: str
    ) -> None:
        rel = template.format(d=directory)
        versions = run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={rel: "cache"})
        assert versions == []
        assert all_events(h) == []
        assert stored_files(h.store_dir) == []
        assert h.shared.unseen_changes_for("cedar", 0) == ([], 0)

    @pytest.mark.parametrize(
        "rel",
        [
            "rebuild/x.txt",
            "my_build/x.txt",
            "build.txt",
            "builds/x.txt",
            ".github/workflows/ci.yml",
            "distribution/x.txt",
            "dist-info/x.txt",
            "node_modules_backup/x.txt",
            "targets/x.txt",
            "src/.gitignore",
            ".gitattributes",
            "build",  # a *file* called build (e.g. a shell script) is a normal file
            "tools/target",
        ],
    )
    def test_names_that_merely_resemble_ignored_directories_are_tracked(self, h: Harness, rel: str) -> None:
        (v,) = run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={rel: "tracked"})
        assert v.path == rel

    def test_a_deletion_below_an_ignored_directory_is_not_recorded(self, h: Harness) -> None:
        put_file(h.shared_root, "node_modules/pkg/index.js", "x")
        (h.shared_root / "node_modules/pkg/index.js").unlink()
        h.shared.command_started("heron", "c1", 1.0)
        assert h.shared.command_finished("heron", "c1", 2.0, [], ["node_modules/pkg/index.js"]) == []

    def test_the_default_cap_is_5_mib_and_strictly_greater_is_excluded(self, h: Harness) -> None:
        versions = run_shared_command(
            h.shared, h.shared_root, "heron", "c1", start=1, end=2,
            write={"at_cap.bin": b"a" * MIB5, "over_cap.bin": b"b" * (MIB5 + 1)},
        )
        assert [v.path for v in versions] == ["at_cap.bin"]
        assert versions[0].size_bytes == MIB5
        assert not store_contains(h.store_dir, b"b" * 1024)
        assert h.shared.unseen_changes_for("cedar", 0)[0][0].path == "at_cap.bin"

    def test_a_configured_cap_applies_to_commands_and_never_reaches_the_status_line(
        self, h: Harness, make_shared: Callable[..., SharedFolderService]
    ) -> None:
        small = make_shared(max_file_bytes=1024)
        versions = run_shared_command(
            small, h.shared_root, "heron", "c1", start=1, end=2,
            write={"fits.txt": b"x" * 1024, "huge.log": b"x" * 1025},
        )
        assert [v.path for v in versions] == ["fits.txt"]
        changes, _ = small.unseen_changes_for("cedar", 0)
        assert [c.path for c in changes] == ["fits.txt"]
        assert small.format_status_segment(changes) == "shared: 1 changed (fits.txt by heron)"

    def test_a_file_that_is_reported_but_oversize_leaves_no_blob_behind(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"big.bin": b"z" * (MIB5 + 1)})
        assert stored_files(h.store_dir) == []


# ==================================================================================================
# Symlink safety at the service level
# ==================================================================================================
class TestSymlinkSafety:
    def test_a_symlink_to_etc_passwd_is_recorded_as_a_link_and_the_target_is_never_read(self, h: Harness) -> None:
        passwd = Path("/etc/passwd")
        target = str(passwd) if passwd.exists() else str(make_outside(h)[0])
        h.shared.command_started("heron", "c1", 1.0)
        os.symlink(target, h.shared_root / "innocent.txt")
        (v,) = h.shared.command_finished("heron", "c1", 2.0, ["innocent.txt"], [])
        assert v.is_symlink is True
        assert v.symlink_target == target
        assert v.blob_sha256 is None
        assert v.size_bytes == 0
        assert stored_files(h.store_dir) == []
        if passwd.exists():
            with pytest.raises((LookupError, FileNotFoundError)):
                BlobStore(h.store_dir).get_bytes(sha256_hex(passwd.read_bytes()))

    @pytest.mark.parametrize(
        "target",
        ["../secret.txt", "../../state.db", "/nonexistent/anywhere", "loop-target", "."],
        ids=["relative-escape", "relative-to-the-database", "broken-absolute", "dangling-relative", "self"],
    )
    def test_relative_broken_and_database_symlinks_are_link_metadata_only(self, h: Harness, target: str) -> None:
        make_outside(h)
        (h.shared_root / "sub").mkdir()
        link = "sub/link" if target == "../../state.db" else "link"
        h.shared.command_started("heron", "c1", 1.0)
        os.symlink(target, h.shared_root / link)
        (v,) = h.shared.command_finished("heron", "c1", 2.0, [link], [])
        assert (v.is_symlink, v.symlink_target, v.blob_sha256) == (True, target, None)
        assert not store_contains(h.store_dir, SECRET)
        assert not store_contains(h.store_dir, SQLITE_MAGIC)

    def test_a_regular_file_replaced_by_a_symlink_is_recorded_as_the_link_not_its_target(self, h: Harness) -> None:
        secret, _ = make_outside(h)
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"note.md": "harmless"})
        h.shared.command_started("heron", "c2", 3.0)
        (h.shared_root / "note.md").unlink()
        os.symlink(str(secret), h.shared_root / "note.md")
        (v,) = h.shared.command_finished("heron", "c2", 4.0, ["note.md"], [])
        assert (v.event_type, v.version_num, v.is_symlink, v.symlink_target) == ("modified", 2, True, str(secret))
        assert not store_contains(h.store_dir, SECRET)

    def test_retargeting_and_unlinking_a_symlink_are_new_versions(self, h: Harness) -> None:
        make_outside(h)
        h.shared.command_started("heron", "c1", 1.0)
        os.symlink("../secret.txt", h.shared_root / "l")
        h.shared.command_finished("heron", "c1", 2.0, ["l"], [])
        h.shared.command_started("heron", "c2", 3.0)
        (h.shared_root / "l").unlink()
        os.symlink("/somewhere/else", h.shared_root / "l")
        (retarget,) = h.shared.command_finished("heron", "c2", 4.0, ["l"], [])
        assert (retarget.version_num, retarget.is_symlink, retarget.symlink_target) == (2, True, "/somewhere/else")
        (h.shared_root / "l").unlink()  # never write through a symlink: remove it first
        (plain,) = run_shared_command(h.shared, h.shared_root, "heron", "c3", start=5, end=6, write={"l": "now a plain file"})
        assert (plain.version_num, plain.is_symlink, plain.symlink_target) == (3, False, None)

    def test_paths_that_traverse_out_of_the_root_or_through_a_symlinked_directory_are_ignored(self, h: Harness) -> None:
        make_outside(h)
        os.symlink("../outside", h.shared_root / "dir_link")
        h.shared.command_started("heron", "c1", 1.0)
        versions = h.shared.command_finished(
            "heron",
            "c1",
            2.0,
            ["../secret.txt", "../state.db", "/etc/passwd", "dir_link/inner.txt", "a/../../secret.txt"],
            ["../secret.txt", "dir_link/inner.txt"],
        )
        assert versions == []
        assert all_events(h) == []
        assert stored_files(h.store_dir) == []

    def test_the_poller_records_a_symlinked_directory_as_a_link_and_never_descends(self, h: Harness) -> None:
        _, outside = make_outside(h)
        os.symlink(str(outside), h.shared_root / "docs")
        put_file(h.shared_root, "real/x.txt", "x")
        got = by_path(h.shared.poll_out_of_command())
        assert set(got) == {"docs", "real/x.txt"}
        assert (got["docs"].is_symlink, got["docs"].symlink_target, got["docs"].author) == (True, str(outside), None)
        assert not store_contains(h.store_dir, SECRET)
        assert h.shared.poll_out_of_command() == []

    def test_a_fifo_in_the_shared_folder_never_hangs_the_poller_or_a_command_report(self, h: Harness) -> None:
        fifo = h.shared_root / "pipe"
        os.mkfifo(fifo)
        put_file(h.shared_root, "ok.txt", "x")

        def exercise() -> list[str]:
            h.shared.command_started("heron", "c1", 1.0)
            reported = h.shared.command_finished("heron", "c1", 2.0, ["pipe"], [])
            polled = h.shared.poll_out_of_command()
            return [v.path for v in (*reported, *polled)]

        finished, box = call_with_timeout(exercise)
        if not finished:
            fail_hung_on_fifo(fifo, "the shared service hung on a FIFO")
        assert "error" not in box
        assert "ok.txt" in box["value"]
        assert "pipe" not in box["value"]  # a FIFO has no content to version


# ==================================================================================================
# Status-line segment
# ==================================================================================================
class TestStatusSegment:
    def test_no_unseen_changes_means_no_segment_at_all(self, h: Harness) -> None:
        assert h.shared.format_status_segment([]) == ""

    def test_the_documented_example(self, h: Harness) -> None:
        changes = [version("plan.md", "heron", seq=1), version("notes.md", None, seq=2)]
        assert h.shared.format_status_segment(changes) == "shared: 2 changed (plan.md by heron, notes.md)"

    def test_a_single_authored_change(self, h: Harness) -> None:
        assert h.shared.format_status_segment([version("plan.md", "heron")]) == "shared: 1 changed (plan.md by heron)"

    def test_an_ambiguous_change_is_labelled_ambiguous_and_names_no_author(self, h: Harness) -> None:
        segment = h.shared.format_status_segment([version("plan.md", "heron", ambiguous=True)])
        assert re.fullmatch(r"shared: 1 changed \(plan\.md\b.*\bambiguous\b.*\)", segment)
        assert " by " not in segment
        assert "heron" not in segment

    def test_mixed_authored_unauthored_and_ambiguous_entries_keep_their_order(self, h: Harness) -> None:
        changes = [
            version("a.txt", "heron", seq=1),
            version("b.txt", None, seq=2),
            version("c.txt", "cedar", ambiguous=True, seq=3),
        ]
        segment = h.shared.format_status_segment(changes)
        assert segment.startswith("shared: 3 changed (a.txt by heron, b.txt, c.txt")
        assert segment.index("a.txt") < segment.index("b.txt") < segment.index("c.txt")

    def test_up_to_five_files_are_named_with_no_overflow_suffix(self, h: Harness) -> None:
        changes = [version(f"f{i}.txt", "heron" if i == 1 else None, seq=i) for i in range(1, 6)]
        assert h.shared.format_status_segment(changes) == (
            "shared: 5 changed (f1.txt by heron, f2.txt, f3.txt, f4.txt, f5.txt)"
        )

    def test_six_files_name_five_then_and_one_more(self, h: Harness) -> None:
        changes = [version(f"f{i}.txt", None, seq=i) for i in range(1, 7)]
        segment = h.shared.format_status_segment(changes)
        assert segment.startswith("shared: 6 changed (f1.txt, f2.txt, f3.txt, f4.txt, f5.txt")
        assert "f6.txt" not in segment
        assert re.search(r"(, | )and 1 more\)$", segment)

    def test_the_count_in_the_header_is_the_total_not_the_five_shown(self, h: Harness) -> None:
        changes = [version(f"f{i:02d}.txt", "heron", seq=i) for i in range(1, 13)]
        segment = h.shared.format_status_segment(changes)
        assert segment.startswith("shared: 12 changed (")
        assert segment.count(".txt") == 5
        assert re.search(r"(, | )and 7 more\)$", segment)

    def test_several_versions_of_one_file_count_once_and_the_latest_attribution_wins(self, h: Harness) -> None:
        changes = [
            version("plan.md", "heron", seq=1),
            version("other.md", None, seq=2),
            version("plan.md", "cedar", seq=3),
            version("plan.md", "cedar", seq=4),
        ]
        segment = h.shared.format_status_segment(changes)
        assert segment.startswith("shared: 2 changed (")
        assert "plan.md by cedar" in segment
        assert "by heron" not in segment
        assert segment.count("plan.md") == 1

    def test_unusual_file_names_are_printed_verbatim(self, h: Harness) -> None:
        segment = h.shared.format_status_segment([version("docs/my file (v2).md", "heron"), version("résumé.md")])
        assert segment == "shared: 2 changed (docs/my file (v2).md by heron, résumé.md)"


class TestUnseenChanges:
    def test_an_agent_never_sees_its_own_unambiguous_changes(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"mine.txt": "1"})
        run_shared_command(h.shared, h.shared_root, "cedar", "c2", start=3, end=4, write={"theirs.txt": "2"})
        put_file(h.shared_root, "drop.txt", "3")
        h.shared.poll_out_of_command()
        changes, cursor = h.shared.unseen_changes_for("heron", 0)
        assert [c.path for c in changes] == ["theirs.txt", "drop.txt"]
        assert cursor == max(r["seq"] for r in all_events(h))
        assert h.shared.format_status_segment(changes) == "shared: 2 changed (theirs.txt by cedar, drop.txt)"

    def test_the_cursor_moves_past_an_agents_own_changes_so_they_are_not_revisited(self, h: Harness) -> None:
        (v,) = run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"mine.txt": "1"})
        changes, cursor = h.shared.unseen_changes_for("heron", 0)
        assert (changes, cursor) == ([], v.seq)
        assert h.shared.unseen_changes_for("heron", cursor) == ([], cursor)

    def test_an_ambiguous_change_is_shown_even_to_an_agent_involved_in_it(self, h: Harness) -> None:
        h.shared.command_started("heron", "c1", 10.0)
        h.shared.command_started("cedar", "c2", 12.0)
        put_file(h.shared_root, "shared.txt", "a")
        h.shared.command_finished("heron", "c1", 15.0, ["shared.txt"], [])
        put_file(h.shared_root, "shared.txt", "b")
        h.shared.command_finished("cedar", "c2", 18.0, ["shared.txt"], [])
        changes, _ = h.shared.unseen_changes_for("heron", 0)
        assert {c.path for c in changes} == {"shared.txt"}
        assert all(c.ambiguous for c in changes)

    def test_only_changes_after_the_given_cursor_are_returned_in_order(self, h: Harness) -> None:
        (a,) = run_shared_command(h.shared, h.shared_root, "cedar", "c1", start=1, end=2, write={"a.txt": "1"})
        run_shared_command(h.shared, h.shared_root, "cedar", "c2", start=3, end=4, write={"b.txt": "1"})
        (c,) = run_shared_command(h.shared, h.shared_root, "flint", "c3", start=5, end=6, write={"c.txt": "1"})
        changes, cursor = h.shared.unseen_changes_for("heron", a.seq)
        assert [x.path for x in changes] == ["b.txt", "c.txt"]
        assert cursor == c.seq
        assert h.shared.unseen_changes_for("heron", cursor) == ([], c.seq)

    def test_an_empty_history_returns_the_cursor_unchanged(self, h: Harness) -> None:
        assert h.shared.unseen_changes_for("heron", 0) == ([], 0)

    def test_deletions_and_renames_are_news_too(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "cedar", "c1", start=1, end=2, write={"draft.md": "hello", "tmp.txt": "t"})
        _, cursor = h.shared.unseen_changes_for("heron", 0)
        h.shared.command_started("cedar", "c2", 3.0)
        os.rename(h.shared_root / "draft.md", h.shared_root / "final.md")
        (h.shared_root / "tmp.txt").unlink()
        h.shared.command_finished("cedar", "c2", 4.0, ["final.md"], ["draft.md", "tmp.txt"])
        changes, _ = h.shared.unseen_changes_for("heron", cursor)
        assert {c.path for c in changes} >= {"final.md", "tmp.txt"}
        assert {c.event_type for c in changes} >= {"renamed", "deleted"}


# ==================================================================================================
# get_diff
# ==================================================================================================
def two_versions(h: Harness, before: bytes | str, after: bytes | str, path: str = "notes.md") -> None:
    run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={path: before})
    run_shared_command(h.shared, h.shared_root, "cedar", "c2", start=3, end=4, write={path: after})


class TestGetDiff:
    def test_summary_unified_diff_and_hunks_for_an_edit_with_an_append(self, h: Harness) -> None:
        two_versions(h, "a\nb\nc\n", "a\nB\nc\nd\n")
        diff = h.shared.get_diff("notes.md", 1, 2)
        assert (diff.path, diff.from_version, diff.to_version) == ("notes.md", 1, 2)
        assert "+2" in diff.summary and "-1" in diff.summary
        lines = diff.unified_diff.splitlines()
        assert "-b" in lines and "+B" in lines and "+d" in lines and " a" in lines and " c" in lines
        assert any(line.startswith("@@ -1,3 +1,4 @@") for line in lines)
        assert [hunk.kind for hunk in diff.hunks] == ["unchanged", "changed", "unchanged", "added"]
        assert diff.hunks[0].text.strip() == "a"
        assert diff.hunks[0].line_count == 1
        assert diff.hunks[3].text.strip() == "d"
        assert diff.hunks[3].line_count == 1

    def test_a_pure_append_is_unchanged_then_added(self, h: Harness) -> None:
        two_versions(h, "a\nb\n", "a\nb\nc\n")
        diff = h.shared.get_diff("notes.md", 1, 2)
        assert [hunk.kind for hunk in diff.hunks] == ["unchanged", "added"]
        assert "+1" in diff.summary

    def test_a_pure_removal_is_unchanged_removed_unchanged(self, h: Harness) -> None:
        two_versions(h, "a\nb\nc\n", "a\nc\n")
        diff = h.shared.get_diff("notes.md", 1, 2)
        assert [hunk.kind for hunk in diff.hunks] == ["unchanged", "removed", "unchanged"]
        assert diff.hunks[1].text.strip() == "b"
        assert "-1" in diff.summary

    def test_a_replacement_is_a_changed_hunk(self, h: Harness) -> None:
        two_versions(h, "a\nb\nc\n", "a\nB\nc\n")
        diff = h.shared.get_diff("notes.md", 1, 2)
        assert [hunk.kind for hunk in diff.hunks] == ["unchanged", "changed", "unchanged"]
        assert "+1" in diff.summary and "-1" in diff.summary

    def test_the_diff_carries_the_attribution_of_the_target_version(self, h: Harness) -> None:
        two_versions(h, "a\n", "a\nb\n")
        diff = h.shared.get_diff("notes.md", 1, 2)
        assert (diff.author, diff.ambiguous) == ("cedar", False)

    def test_the_diff_of_an_ambiguous_version_is_flagged(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c0", start=0, end=1, write={"f.txt": "base\n"})
        h.shared.command_started("heron", "c1", 10.0)
        h.shared.command_started("cedar", "c2", 12.0)
        put_file(h.shared_root, "f.txt", "base\nheron\n")
        h.shared.command_finished("heron", "c1", 15.0, ["f.txt"], [])
        put_file(h.shared_root, "f.txt", "base\nheron\ncedar\n")
        h.shared.command_finished("cedar", "c2", 18.0, ["f.txt"], [])
        diff = h.shared.get_diff("f.txt", 2, 3)
        assert diff.ambiguous is True

    def test_non_adjacent_versions_can_be_compared(self, h: Harness) -> None:
        for i, text in enumerate(("one\n", "two\n", "three\n"), start=1):
            run_shared_command(h.shared, h.shared_root, "heron", f"c{i}", start=i * 2, end=i * 2 + 1, write={"n.txt": text})
        diff = h.shared.get_diff("n.txt", 1, 3)
        assert (diff.from_version, diff.to_version) == (1, 3)
        assert "-one" in diff.unified_diff.splitlines() and "+three" in diff.unified_diff.splitlines()

    def test_identical_content_in_two_versions_yields_an_empty_diff(self, h: Harness) -> None:
        for i, text in enumerate(("same\n", "different\n", "same\n"), start=1):
            run_shared_command(h.shared, h.shared_root, "heron", f"c{i}", start=i * 2, end=i * 2 + 1, write={"n.txt": text})
        diff = h.shared.get_diff("n.txt", 1, 3)
        assert diff.unified_diff == ""
        assert {hunk.kind for hunk in diff.hunks} <= {"unchanged"}

    def test_diffing_against_a_deletion_shows_every_line_removed(self, h: Harness) -> None:
        run_shared_command(h.shared, h.shared_root, "heron", "c1", start=1, end=2, write={"gone.txt": "a\nb\nc\n"})
        run_shared_command(h.shared, h.shared_root, "heron", "c2", start=3, end=4, remove=("gone.txt",))
        diff = h.shared.get_diff("gone.txt", 1, 2)
        assert "-3" in diff.summary
        assert [line for line in diff.unified_diff.splitlines() if line.startswith("-") and not line.startswith("---")] == [
            "-a",
            "-b",
            "-c",
        ]

    def test_binary_files_have_no_textual_diff(self, h: Harness) -> None:
        two_versions(h, b"\x89PNG\r\n\x1a\n\x00\x00data1", b"\x89PNG\r\n\x1a\n\x00\x00data2", path="img.png")
        diff = h.shared.get_diff("img.png", 1, 2)
        assert diff.unified_diff == ""
        assert "binary" in diff.summary.lower()

    def test_text_that_is_not_valid_utf8_does_not_crash(self, h: Harness) -> None:
        two_versions(h, b"caf\xe9\n", b"caf\xe9!\n", path="latin1.txt")
        diff = h.shared.get_diff("latin1.txt", 1, 2)
        assert isinstance(diff.unified_diff, str)
        assert isinstance(diff.summary, str)

    def test_unknown_paths_versions_and_traversal_are_errors(self, h: Harness) -> None:
        two_versions(h, "a\n", "b\n")
        make_outside(h)
        for args in (("nope.md", 1, 2), ("notes.md", 1, 99), ("notes.md", 0, 1), ("../secret.txt", 1, 2), ("/etc/passwd", 1, 2)):
            with pytest.raises((LookupError, ValueError, FileNotFoundError)):
                h.shared.get_diff(*args)


# --------------------------------------------------------------------------------------------------
# Poller stat-signature caching, monotonic settling, and DB lock decoupling
# --------------------------------------------------------------------------------------------------
class TestPollerStatCacheAndLocking:
    @staticmethod
    def _make_service(
        h: Harness, clock: list[float]
    ) -> SharedFolderService:
        return SharedFolderService(
            h.db,
            h.shared_root,
            h.store_dir,
            monotonic=lambda: clock[0],
        )

    @staticmethod
    def _count_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
        import board_harness.server.shared.attribution as attr_mod

        reads: list[str] = []
        orig = attr_mod.safe_read_bytes

        def wrapped(shared_root: Path, rel_path: str, max_bytes: int) -> bytes | None:
            reads.append(rel_path)
            return orig(shared_root, rel_path, max_bytes)

        monkeypatch.setattr(attr_mod, "safe_read_bytes", wrapped)
        return reads

    def test_unchanged_files_are_not_read_once_settled(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from board_harness.server.shared.attribution import SETTLE_S

        clock = [100.0]
        svc = self._make_service(h, clock)
        reads = self._count_reads(monkeypatch)

        put_file(h.shared_root, "a.txt", "alpha")
        put_file(h.shared_root, "sub/b.txt", "beta")

        ev1 = svc.poll_out_of_command()
        assert {v.path for v in ev1} == {"a.txt", "sub/b.txt"}
        assert sorted(reads) == ["a.txt", "sub/b.txt"]

        # Advance past SETTLE_S: this pass hashes once more and settles both entries.
        reads.clear()
        clock[0] += SETTLE_S + 0.1
        assert svc.poll_out_of_command() == []
        assert sorted(reads) == ["a.txt", "sub/b.txt"]

        # Settled pass: zero reads, zero events.
        reads.clear()
        clock[0] += 1.0
        assert svc.poll_out_of_command() == []
        assert reads == []

    def test_inside_settle_window_files_are_still_read(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = [100.0]
        svc = self._make_service(h, clock)
        reads = self._count_reads(monkeypatch)

        put_file(h.shared_root, "a.txt", "alpha")
        put_file(h.shared_root, "b.txt", "beta")

        assert len(svc.poll_out_of_command()) == 2
        reads.clear()

        # Without advancing the clock past SETTLE_S, every file is still hashed.
        assert svc.poll_out_of_command() == []
        assert sorted(reads) == ["a.txt", "b.txt"]

    def test_same_size_rewrite_with_restored_mtime_is_detected(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from board_harness.server.shared.attribution import SETTLE_S

        clock = [100.0]
        svc = self._make_service(h, clock)
        reads = self._count_reads(monkeypatch)

        target = put_file(h.shared_root, "data.txt", "AAAA1111")
        st_before = os.lstat(target)

        assert len(svc.poll_out_of_command()) == 1
        clock[0] += SETTLE_S + 0.1
        assert svc.poll_out_of_command() == []
        reads.clear()
        assert svc.poll_out_of_command() == []
        assert reads == []

        # Same-size rewrite with original mtime restored (ctime changes on POSIX/APFS/VirtioFS).
        target.write_bytes(b"BBBB2222")
        os.utime(target, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))

        events = svc.poll_out_of_command()
        assert len(events) == 1
        assert events[0].path == "data.txt"
        assert events[0].event_type == "modified"
        assert events[0].blob_sha256 == sha256_hex(b"BBBB2222")

    def test_normal_edit_is_detected_after_settling(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from board_harness.server.shared.attribution import SETTLE_S

        clock = [100.0]
        svc = self._make_service(h, clock)
        reads = self._count_reads(monkeypatch)

        put_file(h.shared_root, "notes.md", "v1\n")
        assert len(svc.poll_out_of_command()) == 1
        clock[0] += SETTLE_S + 0.1
        assert svc.poll_out_of_command() == []
        reads.clear()
        assert svc.poll_out_of_command() == []
        assert reads == []

        put_file(h.shared_root, "notes.md", "v2 updated content\n")
        events = svc.poll_out_of_command()
        assert len(events) == 1
        assert events[0].path == "notes.md"
        assert events[0].event_type == "modified"
        assert events[0].blob_sha256 == sha256_hex(b"v2 updated content\n")

    def test_version_recorded_by_command_is_not_duplicated_and_settles(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from board_harness.server.shared.attribution import SETTLE_S

        clock = [100.0]
        svc = self._make_service(h, clock)
        reads = self._count_reads(monkeypatch)

        put_file(h.shared_root, "plan.md", "draft 1")
        assert len(svc.poll_out_of_command()) == 1
        clock[0] += SETTLE_S + 0.1
        assert svc.poll_out_of_command() == []
        reads.clear()
        assert svc.poll_out_of_command() == []
        assert reads == []

        # Modify via a command: recorded once with agent attribution.
        run_shared_command(
            svc, h.shared_root, "heron", "c1", start=1.0, end=2.0, write={"plan.md": "draft 2 from heron"}
        )
        reads.clear()

        # Next poll sees changed stat, reads plan.md once, finds digest already recorded -> 0 events.
        assert svc.poll_out_of_command() == []
        assert reads == ["plan.md"]

        # Advance clock past SETTLE_S: first poll hashes and settles, second poll performs 0 reads.
        reads.clear()
        clock[0] += SETTLE_S + 0.1
        assert svc.poll_out_of_command() == []
        assert reads == ["plan.md"]

        reads.clear()
        clock[0] += 1.0
        assert svc.poll_out_of_command() == []
        assert reads == []

    def test_delete_and_recreate_is_detected(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from board_harness.server.shared.attribution import SETTLE_S

        clock = [100.0]
        svc = self._make_service(h, clock)
        reads = self._count_reads(monkeypatch)

        p = put_file(h.shared_root, "ephemeral.txt", "first life")
        assert len(svc.poll_out_of_command()) == 1
        clock[0] += SETTLE_S + 0.1
        assert svc.poll_out_of_command() == []
        reads.clear()
        assert svc.poll_out_of_command() == []
        assert reads == []

        p.unlink()
        del_events = svc.poll_out_of_command()
        assert len(del_events) == 1
        assert del_events[0].event_type == "deleted"

        put_file(h.shared_root, "ephemeral.txt", "second life")
        reads.clear()
        re_events = svc.poll_out_of_command()
        assert len(re_events) == 1
        assert re_events[0].event_type == "created"
        assert re_events[0].blob_sha256 == sha256_hex(b"second life")
        assert reads == ["ephemeral.txt"]

    def test_new_service_instance_starts_cold(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from board_harness.server.shared.attribution import SETTLE_S

        clock = [100.0]
        svc1 = self._make_service(h, clock)
        reads = self._count_reads(monkeypatch)

        put_file(h.shared_root, "one.txt", "1")
        put_file(h.shared_root, "two.txt", "2")
        assert len(svc1.poll_out_of_command()) == 2
        clock[0] += SETTLE_S + 0.1
        assert svc1.poll_out_of_command() == []
        reads.clear()
        assert svc1.poll_out_of_command() == []
        assert reads == []

        # Cold service over the same DB and folder hashes every file once and records 0 events.
        svc2 = self._make_service(h, clock)
        reads.clear()
        assert svc2.poll_out_of_command() == []
        assert sorted(reads) == ["one.txt", "two.txt"]

    def test_database_is_free_during_poller_hashing(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import board_harness.server.shared.attribution as attr_mod

        clock = [100.0]
        svc = self._make_service(h, clock)
        put_file(h.shared_root, "big.bin", b"x" * 1024)

        orig = attr_mod.safe_read_bytes
        entered = threading.Event()
        query_ok = threading.Event()
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                assert entered.wait(timeout=5.0)
                row = h.db.query_one("SELECT 1 AS ok")
                assert row is not None and int(row["ok"]) == 1
                query_ok.set()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
                query_ok.set()

        def hooked_read(shared_root: Path, rel_path: str, max_bytes: int) -> bytes | None:
            entered.set()
            assert query_ok.wait(timeout=2.0), "DB query blocked while poller was hashing"
            return orig(shared_root, rel_path, max_bytes)

        monkeypatch.setattr(attr_mod, "safe_read_bytes", hooked_read)
        t = threading.Thread(target=worker)
        t.start()
        try:
            events = svc.poll_out_of_command()
        finally:
            t.join(timeout=5.0)

        assert not errors
        assert query_ok.is_set()
        assert len(events) == 1

    def test_database_is_free_during_command_finished_hashing(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import board_harness.server.shared.attribution as attr_mod

        clock = [100.0]
        svc = self._make_service(h, clock)
        svc.command_started("heron", "c1", 10.0)
        put_file(h.shared_root, "cmd.bin", b"y" * 1024)

        orig = attr_mod.safe_read_bytes
        entered = threading.Event()
        query_ok = threading.Event()
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                assert entered.wait(timeout=5.0)
                row = h.db.query_one("SELECT 1 AS ok")
                assert row is not None and int(row["ok"]) == 1
                query_ok.set()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
                query_ok.set()

        def hooked_read(shared_root: Path, rel_path: str, max_bytes: int) -> bytes | None:
            entered.set()
            assert query_ok.wait(timeout=2.0), "DB query blocked while command_finished was hashing"
            return orig(shared_root, rel_path, max_bytes)

        monkeypatch.setattr(attr_mod, "safe_read_bytes", hooked_read)
        t = threading.Thread(target=worker)
        t.start()
        try:
            events = svc.command_finished("heron", "c1", 11.0, ["cmd.bin"], [])
        finally:
            t.join(timeout=5.0)

        assert not errors
        assert query_ok.is_set()
        assert len(events) == 1 and events[0].author == "heron"
