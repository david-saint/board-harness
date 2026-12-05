"""Lightweight symlink-safe `(mtime_ns, size)` snapshotter for `/shared`."""
from __future__ import annotations

import os
import stat
from pathlib import Path

from board_harness.core.config import DEFAULT_IGNORED_DIRS

IGNORED_DIRS: frozenset[str] = frozenset(DEFAULT_IGNORED_DIRS)
DEFAULT_MAX_FILE_BYTES = 5 * 1024 * 1024  # 5 MiB


def scan_shared_tree(
    root: Path,
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> dict[str, tuple[int, int]]:
    """Walk *root* without following symlinks and map POSIX relative paths to `(mtime_ns, size)`.

    Skips directories named in `DEFAULT_IGNORED_DIRS`, skips all symlinks (file, directory,
    dangling, or cyclic), skips non-regular files (such as FIFOs/sockets), skips files larger
    than *max_file_bytes*, and ignores unreadable subdirectories.
    """
    root_path = Path(root)
    snapshot: dict[str, tuple[int, int]] = {}

    def _walk(dirpath: Path, prefix: str) -> None:
        try:
            with os.scandir(dirpath) as entries:
                for entry in entries:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    mode = st.st_mode
                    if stat.S_ISLNK(mode):
                        continue
                    name = entry.name
                    rel = f"{prefix}/{name}" if prefix else name
                    if stat.S_ISDIR(mode):
                        if name in IGNORED_DIRS:
                            continue
                        _walk(Path(entry.path), rel)
                    elif stat.S_ISREG(mode):
                        if st.st_size > max_file_bytes:
                            continue
                        snapshot[rel] = (st.st_mtime_ns, st.st_size)
        except OSError:
            return

    _walk(root_path, "")
    return snapshot


def _still_exists_regular(root: Path, rel_path: str) -> bool:
    """Return True if *rel_path* under *root* still exists on disk as a regular file (e.g. grew past size cap)."""
    try:
        st = os.lstat(root / rel_path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def diff_snapshots(
    before: dict[str, tuple[int, int]],
    after: dict[str, tuple[int, int]],
    *,
    root: Path | None = None,
) -> tuple[list[str], list[str]]:
    """Compare two snapshots and return sorted `(changed_paths, deleted_paths)` lists.

    When *root* is supplied, paths absent from *after* that still exist on disk as regular files
    (for instance, a file that grew past `max_file_bytes`) are not misclassified as deleted.
    """
    changed = sorted(path for path, sig in after.items() if before.get(path) != sig)
    if root is None:
        deleted = sorted(path for path in before if path not in after)
    else:
        root_path = Path(root)
        deleted = sorted(
            path
            for path in before
            if path not in after and not _still_exists_regular(root_path, path)
        )
    return changed, deleted
