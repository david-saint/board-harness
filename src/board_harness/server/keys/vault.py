"""One-shot, in-memory, 0600 AF_UNIX socket key hand-off vault.

API keys are held strictly in process memory, never exported to ``os.environ``,
never written to disk, and never exposed in ``repr``, ``str``, logs, or exceptions.
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import stat
import threading
import time
from pathlib import Path

_UMASK_LOCK = threading.Lock()
_RECV_CHUNK_BYTES = 65_536


class KeyVaultError(RuntimeError):
    """Raised when the one-shot Unix-socket key hand-off fails."""


class KeyVault:
    """In-memory store for provider API keys populated once via a 0600 Unix socket."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._keys: dict[str, str] = {}

    def __repr__(self) -> str:
        with self._lock:
            count = len(self._keys)
        return f"KeyVault(loaded={count})"

    def __str__(self) -> str:
        return repr(self)

    def get(self, key_name: str) -> str | None:
        """Return the in-memory secret for *key_name*, or ``None`` if absent."""
        with self._lock:
            return self._keys.get(key_name)

    def start_unix_socket_receiver(
        self,
        socket_path: Path,
        required_keys: set[str],
        timeout_s: float = 30.0,
    ) -> dict[str, str]:
        """Bind a 0600 AF_UNIX socket, accept one JSON key payload, and unlink immediately.

        This call blocks until the hand-off completes or *timeout_s* elapses (as a total
        absolute deadline covering both ``accept`` and reading to EOF). On any error,
        the socket (if bound by this call) is unlinked and no partial keys are retained.
        """
        path = Path(socket_path)
        deadline = time.monotonic() + float(timeout_s)
        self._prepare_socket_path(path)

        server: socket.socket | None = None
        conn: socket.socket | None = None
        bound_socket = False

        try:
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            with _UMASK_LOCK:
                prev_umask = os.umask(0o177)
                try:
                    server.bind(str(path))
                    bound_socket = True
                except OSError:
                    raise KeyVaultError("Failed to bind key hand-off Unix socket") from None
                finally:
                    os.umask(prev_umask)

            try:
                os.chmod(path, 0o600)
                server.listen(1)
            except OSError:
                raise KeyVaultError("Failed to configure key hand-off Unix socket") from None

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise KeyVaultError("Timed out waiting for key hand-off connection")

            server.settimeout(remaining)
            try:
                conn, _ = server.accept()
            except TimeoutError:
                raise KeyVaultError("Timed out waiting for key hand-off connection") from None
            except OSError:
                raise KeyVaultError("Failed accepting key hand-off connection") from None

            # Immediately tear down the rendezvous point so no second client can connect.
            self._close_quietly(server)
            server = None
            if bound_socket:
                self._unlink_quietly(path)
                bound_socket = False

            raw = self._read_all_until_deadline(conn, deadline)
            self._close_quietly(conn)
            conn = None

            loaded = self._parse_and_validate(raw, required_keys)
            with self._lock:
                self._keys = dict(loaded)
            return dict(loaded)
        finally:
            self._close_quietly(conn)
            self._close_quietly(server)
            if bound_socket:
                self._unlink_quietly(path)

    @staticmethod
    def _prepare_socket_path(path: Path) -> None:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return
        except OSError:
            raise KeyVaultError("Cannot inspect key hand-off socket path") from None

        if not stat.S_ISSOCK(st.st_mode):
            raise KeyVaultError("Key hand-off path is occupied by a non-socket entry")

        try:
            os.unlink(path)
        except OSError:
            raise KeyVaultError("Failed to remove stale key hand-off socket") from None

    @staticmethod
    def _read_all_until_deadline(conn: socket.socket, deadline: float) -> bytes:
        chunks: list[bytes] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise KeyVaultError("Timed out reading key hand-off payload")
            conn.settimeout(remaining)
            try:
                chunk = conn.recv(_RECV_CHUNK_BYTES)
            except TimeoutError:
                raise KeyVaultError("Timed out reading key hand-off payload") from None
            except OSError:
                raise KeyVaultError("Failed reading key hand-off payload") from None
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _parse_and_validate(raw: bytes, required_keys: set[str]) -> dict[str, str]:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise KeyVaultError("Key hand-off payload is not valid UTF-8") from None

        if not text.strip():
            raise KeyVaultError("Key hand-off payload is empty")

        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            raise KeyVaultError("Key hand-off payload is not valid JSON") from None

        if not isinstance(parsed, dict):
            raise KeyVaultError("Key hand-off payload must be a JSON object")

        missing = sorted(key for key in required_keys if key not in parsed)
        if missing:
            raise KeyVaultError(f"Missing required API keys: {', '.join(missing)}")

        validated: dict[str, str] = {}
        for key, value in parsed.items():
            if not isinstance(key, str) or not key:
                raise KeyVaultError("Key hand-off payload contains an invalid key name")
            if not isinstance(value, str) or not value:
                raise KeyVaultError(f"Key hand-off value for {key} must be a non-empty string")
            validated[key] = value

        return validated

    @staticmethod
    def _close_quietly(sock: socket.socket | None) -> None:
        if sock is None:
            return
        with contextlib.suppress(OSError):
            sock.close()

    @staticmethod
    def _unlink_quietly(path: Path) -> None:
        with contextlib.suppress(OSError):
            os.unlink(path)
