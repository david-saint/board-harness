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


def diff_snapshots(
    before: dict[str, tuple[int, int]],
    after: dict[str, tuple[int, int]],
) -> tuple[list[str], list[str]]:
    """Compare two snapshots and return sorted `(changed_paths, deleted_paths)` lists."""
    changed = sorted(path for path, sig in after.items() if before.get(path) != sig)
    deleted = sorted(path for path in before if path not in after)
    return changed, deleted
