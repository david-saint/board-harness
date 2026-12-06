"""Symlink-safe, traversal-proof filesystem helpers for the shared folder.

Every filesystem walk and file read uses directory-descriptor (`dir_fd`) traversal with
`O_NOFOLLOW` and `lstat`, never dereferencing symlinks or blocking on FIFOs/devices.
"""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

IGNORED_DIRS: frozenset[str] = frozenset(
    {".git", "node_modules", ".venv", "__pycache__", "target", "dist", "build"}
)


@dataclass(frozen=True)
class FileStatEntry:
    size: int
    mtime_ns: int
    is_symlink: bool
    symlink_target: str | None
    ctime_ns: int = 0
    ino: int = 0


def normalize_rel_path(rel_path: str) -> list[str] | None:
    """Validate *rel_path* as a clean POSIX relative path inside `/shared`.

    Returns the non-empty path segments if valid, or ``None`` if the path is empty,
    absolute, contains NUL bytes, or attempts traversal (``.`` / ``..``).
    """
    if not rel_path or "\x00" in rel_path or rel_path.startswith("/") or "\\" in rel_path:
        return None
    parts = rel_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return parts


def is_ignored_path(rel_path: str, ignored_dirs: frozenset[str] = IGNORED_DIRS) -> bool:
    """Return True if any parent directory component of *rel_path* is in *ignored_dirs*."""
    parts = normalize_rel_path(rel_path)
    if parts is None:
        return True
    return any(parent in ignored_dirs for parent in parts[:-1])


def _open_parent_dir_fd(shared_root: Path, parent_parts: list[str]) -> int | None:
    """Walk *parent_parts* under *shared_root* using ``O_DIRECTORY | O_NOFOLLOW``.

    Returns an open file descriptor for the final parent directory (caller must close),
    or ``None`` if any component does not exist, is a symlink, or is not a directory.
    """
    dir_flags = os.O_RDONLY | os.O_DIRECTORY
    nofollow_flags = dir_flags | getattr(os, "O_NOFOLLOW", 0)
    try:
        cur_fd = os.open(os.fspath(shared_root), dir_flags)
    except OSError:
        return None

    for part in parent_parts:
        try:
            next_fd = os.open(part, nofollow_flags, dir_fd=cur_fd)
        except OSError:
            os.close(cur_fd)
            return None
        os.close(cur_fd)
        cur_fd = next_fd
    return cur_fd


def safe_stat_entry(shared_root: Path, rel_path: str) -> FileStatEntry | None:
    """Inspect a single path under *shared_root* without following symlinks.

    Returns ``FileStatEntry`` for regular files and symlinks, or ``None`` for missing paths,
    directories, FIFOs, devices, symlinked parents, or invalid/escaping paths.
    """
    parts = normalize_rel_path(rel_path)
    if parts is None:
        return None
    parent_fd = _open_parent_dir_fd(shared_root, parts[:-1])
    if parent_fd is None:
        return None
    leaf = parts[-1]
    try:
        lst = os.lstat(leaf, dir_fd=parent_fd)
        if stat.S_ISLNK(lst.st_mode):
            target = os.readlink(leaf, dir_fd=parent_fd)
            return FileStatEntry(
                size=0,
                mtime_ns=lst.st_mtime_ns,
                is_symlink=True,
                symlink_target=target,
                ctime_ns=lst.st_ctime_ns,
                ino=lst.st_ino,
            )
        if stat.S_ISREG(lst.st_mode):
            return FileStatEntry(
                size=lst.st_size,
                mtime_ns=lst.st_mtime_ns,
                is_symlink=False,
                symlink_target=None,
                ctime_ns=lst.st_ctime_ns,
                ino=lst.st_ino,
            )
        return None
    except OSError:
        return None
    finally:
        os.close(parent_fd)


def safe_read_bytes(shared_root: Path, rel_path: str, max_bytes: int) -> bytes | None:
    """Read a regular file under *shared_root* strictly without following symlinks.

    Returns ``None`` if the path escapes *shared_root*, traverses a symlink, is itself a
    symlink/directory/FIFO/special file, does not exist, or exceeds *max_bytes*.
    """
    parts = normalize_rel_path(rel_path)
    if parts is None or max_bytes < 0:
        return None
    parent_fd = _open_parent_dir_fd(shared_root, parts[:-1])
    if parent_fd is None:
        return None
    leaf = parts[-1]
    fd: int | None = None
    try:
        lst = os.lstat(leaf, dir_fd=parent_fd)
        if not stat.S_ISREG(lst.st_mode) or lst.st_size > max_bytes:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(leaf, flags, dir_fd=parent_fd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None

        chunks: list[bytes] = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(65_536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            return None
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent_fd)


def safe_walk(
    shared_root: Path,
    max_bytes: int,
    ignored_dirs: frozenset[str] = IGNORED_DIRS,
) -> dict[str, FileStatEntry]:
    """Walk *shared_root* without following symlinks, skipping ignored dirs and special files."""
    result: dict[str, FileStatEntry] = {}
    dir_flags = os.O_RDONLY | os.O_DIRECTORY
    nofollow_dir_flags = dir_flags | getattr(os, "O_NOFOLLOW", 0)

    try:
        root_fd = os.open(os.fspath(shared_root), dir_flags)
    except OSError:
        return result

    def _walk_dir(dir_fd: int, prefix: str) -> None:
        try:
            names = os.listdir(dir_fd)
        except OSError:
            return
        for name in names:
            rel = f"{prefix}/{name}" if prefix else name
            try:
                lst = os.lstat(name, dir_fd=dir_fd)
            except OSError:
                continue

            if stat.S_ISLNK(lst.st_mode):
                try:
                    target = os.readlink(name, dir_fd=dir_fd)
                except OSError:
                    continue
                result[rel] = FileStatEntry(
                    size=0,
                    mtime_ns=lst.st_mtime_ns,
                    is_symlink=True,
                    symlink_target=target,
                    ctime_ns=lst.st_ctime_ns,
                    ino=lst.st_ino,
                )
            elif stat.S_ISDIR(lst.st_mode):
                if name in ignored_dirs:
                    continue
                try:
                    child_fd = os.open(name, nofollow_dir_flags, dir_fd=dir_fd)
                except OSError:
                    continue
                try:
                    _walk_dir(child_fd, rel)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(lst.st_mode) and lst.st_size <= max_bytes:
                result[rel] = FileStatEntry(
                    size=lst.st_size,
                    mtime_ns=lst.st_mtime_ns,
                    is_symlink=False,
                    symlink_target=None,
                    ctime_ns=lst.st_ctime_ns,
                    ino=lst.st_ino,
                )
            # FIFOs, sockets, and block/char devices are skipped safely.

    try:
        _walk_dir(root_fd, "")
    finally:
        os.close(root_fd)

    return result
