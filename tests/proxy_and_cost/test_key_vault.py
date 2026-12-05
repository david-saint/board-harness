"""``board_harness.server.keys.vault.KeyVault`` - one-shot, in-memory, ``0600`` Unix-socket key hand-off.

SPEC.md ("API keys" -> *Hand-off*): after the server container starts, the Mac launcher pipes the provider keys
once through ``docker exec -i`` into an internal ``0600`` Unix socket.  The server reads them into memory and
*immediately* closes and unlinks the socket.  Nothing touches disk and ``docker inspect`` shows nothing.

Contract clarifications this module pins (API_CONTRACTS.md section 3 is silent on them):

* ``KeyVault()`` takes no constructor arguments.
* ``start_unix_socket_receiver`` is a *blocking, synchronous* call (the server runs it in a worker thread /
  before the event loop starts).  It returns the loaded ``dict[str, str]`` and also stores it for ``get``.
* Every failure mode - malformed payload, missing / empty / non-string required key, timeout, a path that is
  occupied by something that is not a socket - raises ``KeyVaultError`` (importable from the same module),
  and the error text never contains a secret value.
* A failed hand-off retains *nothing*: no partially loaded keys.
"""
# ruff: noqa: I001
# ^ board_harness.server.* does not exist until Wave 2, so ruff cannot yet classify it as first-party and
#   would demand an order that flips the moment the modules land.  The order below is the final one.
from __future__ import annotations

import json
import logging
import os
import socket
import stat
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from proxy_cost_support import all_log_text

from board_harness.server.keys.vault import KeyVault, KeyVaultError

REQUIRED = {"ANTHROPIC_API_KEY", "GEMINI_API_KEY"}
SECRET_A = "sk-ant-api03-VAULTSECRET-AAAAAAAAAAAAAAAA"
SECRET_G = "AIzaSyVAULTSECRET-GGGGGGGGGGGGGGGGGGGG"
SECRET_O = "sk-or-v1-VAULTSECRET-OOOOOOOOOOOOOOOOOOOO"
PAYLOAD = {"ANTHROPIC_API_KEY": SECRET_A, "GEMINI_API_KEY": SECRET_G}

POLL_S = 0.002
READY_DEADLINE_S = 5.0


# --------------------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------------------
@pytest.fixture
def pool() -> Iterator[ThreadPoolExecutor]:
    executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="vault-test")
    try:
        yield executor
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


@contextmanager
def process_umask(value: int) -> Iterator[None]:
    """Hold a process-wide umask for the whole hand-off (restored only after the receiver has returned, so
    an implementation that juggles ``os.umask`` around ``bind`` cannot race our restore)."""
    previous = os.umask(value)
    try:
        yield
    finally:
        os.umask(previous)


def start_receiver(
    pool: ThreadPoolExecutor,
    vault: KeyVault,
    path: Path,
    *,
    required: set[str] | None = None,
    timeout_s: float = 8.0,
) -> Future[dict[str, str]]:
    return pool.submit(
        lambda: vault.start_unix_socket_receiver(
            socket_path=path,
            required_keys=set(REQUIRED if required is None else required),
            timeout_s=timeout_s,
        )
    )


def wait_for(predicate: Callable[[], bool], *, what: str, timeout_s: float = READY_DEADLINE_S) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(POLL_S)
    raise AssertionError(f"timed out waiting for {what}")


def try_connect_once(path: Path) -> socket.socket | None:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(str(path))
    except (FileNotFoundError, ConnectionRefusedError):
        sock.close()
        return None
    return sock


def connect(path: Path) -> socket.socket:
    """Connect as the launcher would, retrying until the receiver has bound *and* started listening."""
    deadline = time.monotonic() + READY_DEADLINE_S
    while True:
        sock = try_connect_once(path)
        if sock is not None:
            return sock
        if time.monotonic() > deadline:
            raise AssertionError("receiver never became connectable")
        time.sleep(POLL_S)


def encode(payload: bytes | str | dict[str, Any]) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        return payload.encode()
    return json.dumps(payload).encode()


def drain_until_closed(sock: socket.socket) -> None:
    sock.settimeout(2.0)
    try:
        while sock.recv(4096):
            pass
    except (TimeoutError, ConnectionResetError, OSError):
        pass


def deliver(
    path: Path,
    payload: bytes | str | dict[str, Any],
    *,
    chunk_size: int | None = None,
    tolerate_disconnect: bool = False,
) -> None:
    """Act as ``docker exec -i``: connect, write the JSON, half-close, wait for the server to hang up."""
    raw = encode(payload)
    sock = connect(path)
    try:
        step = chunk_size or max(len(raw), 1)
        for i in range(0, len(raw), step):
            sock.sendall(raw[i : i + step])
        sock.shutdown(socket.SHUT_WR)
        drain_until_closed(sock)
    except (BrokenPipeError, ConnectionResetError):
        if not tolerate_disconnect:
            raise
    finally:
        sock.close()


def gone(path: Path) -> bool:
    return not os.path.lexists(path)


def rendered(vault: object) -> list[str]:
    """Every common way an object ends up inside a log line, f-string or assertion diff."""
    return [
        repr(vault),
        str(vault),
        f"{vault}",
        f"{vault!r}",
        f"{vault!s}",
        "%s" % (vault,),  # noqa: UP031 - deliberately exercising %-formatting
        "%r" % (vault,),  # noqa: UP031
        format(vault),
        repr([vault]),
        str({"vault": vault}),
        str((vault,)),
    ]


# --------------------------------------------------------------------------------------------------
# socket creation
# --------------------------------------------------------------------------------------------------
class TestSocketCreation:
    @pytest.mark.parametrize("umask", [0o777, 0o022, 0o000], ids=["umask-777", "umask-022", "umask-000"])
    def test_socket_is_an_af_unix_socket_with_exactly_0600_regardless_of_process_umask(
        self, pool: ThreadPoolExecutor, short_dir: Path, umask: int
    ) -> None:
        """A naive ``bind()`` inherits the umask (0 under 777, 0755 under 022, 0777 under 000).  The vault
        must end up at exactly ``0o600`` in all three, never wider and never accidentally narrower."""
        path = short_dir / "keys.sock"
        vault = KeyVault()
        with process_umask(umask):
            future = start_receiver(pool, vault, path)
            wait_for(
                lambda: os.path.lexists(path) and stat.S_IMODE(os.lstat(path).st_mode) == 0o600,
                what="a 0600 socket file",
            )
            st = os.lstat(path)
            assert stat.S_ISSOCK(st.st_mode), "the rendezvous point must be a Unix socket, not a regular file"
            assert stat.S_IMODE(st.st_mode) == 0o600
            deliver(path, PAYLOAD)
            future.result(timeout=5)

    def test_socket_is_the_only_filesystem_artifact_while_waiting_and_nothing_remains_after(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path)
        wait_for(lambda: os.path.lexists(path), what="socket to appear")
        assert sorted(p.name for p in short_dir.iterdir()) == ["keys.sock"], "no temp / lock / key files"
        deliver(path, PAYLOAD)
        future.result(timeout=5)
        assert list(short_dir.iterdir()) == []

    def test_receiver_works_when_called_with_positional_arguments_and_default_timeout(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        """Pins the contract signature order: ``(socket_path, required_keys, timeout_s=30.0)``."""
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = pool.submit(vault.start_unix_socket_receiver, path, set(REQUIRED))
        deliver(path, PAYLOAD)
        assert future.result(timeout=5) == {**PAYLOAD}


# --------------------------------------------------------------------------------------------------
# the happy hand-off
# --------------------------------------------------------------------------------------------------
class TestSuccessfulHandoff:
    def test_keys_are_loaded_into_memory_and_socket_is_unlinked_immediately(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path)
        deliver(path, PAYLOAD)
        returned = future.result(timeout=5)

        assert returned["ANTHROPIC_API_KEY"] == SECRET_A
        assert returned["GEMINI_API_KEY"] == SECRET_G
        assert vault.get("ANTHROPIC_API_KEY") == SECRET_A
        assert vault.get("GEMINI_API_KEY") == SECRET_G
        assert not path.exists(), "socket file must be gone the moment the receiver returns"
        assert gone(path)

    def test_get_returns_none_for_unknown_names_and_for_a_vault_that_never_loaded(self) -> None:
        assert KeyVault().get("ANTHROPIC_API_KEY") is None
        assert KeyVault().get("") is None

    def test_get_unknown_key_is_none_after_a_successful_load(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path)
        deliver(path, PAYLOAD)
        future.result(timeout=5)
        assert vault.get("OPENROUTER_API_KEY") is None
        assert vault.get("anthropic_api_key") is None, "key names are case-sensitive"

    def test_all_three_provider_keys_round_trip(self, pool: ThreadPoolExecutor, short_dir: Path) -> None:
        path = short_dir / "keys.sock"
        payload = {**PAYLOAD, "OPENROUTER_API_KEY": SECRET_O}
        vault = KeyVault()
        future = start_receiver(pool, vault, path, required=set(payload))
        deliver(path, payload)
        future.result(timeout=5)
        assert {k: vault.get(k) for k in payload} == payload

    def test_extra_keys_beyond_the_required_set_do_not_fail_the_handoff(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path, required={"ANTHROPIC_API_KEY"})
        deliver(path, {**PAYLOAD, "OPENROUTER_API_KEY": SECRET_O})
        returned = future.result(timeout=5)
        assert returned["ANTHROPIC_API_KEY"] == SECRET_A
        assert vault.get("ANTHROPIC_API_KEY") == SECRET_A
        assert gone(path)

    def test_pretty_printed_newline_terminated_json_written_in_tiny_chunks_is_reassembled(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        """``docker exec -i`` delivers whatever the shell piped: indentation, a trailing newline, and
        arbitrary segmentation (here 3 bytes at a time, splitting inside keys, values and escapes)."""
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path)
        deliver(path, json.dumps(PAYLOAD, indent=2) + "\n", chunk_size=3)
        assert future.result(timeout=5)["GEMINI_API_KEY"] == SECRET_G

    def test_payload_far_larger_than_one_recv_buffer_is_read_to_eof(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        """Catches a receiver that does a single ``recv(4096)`` / ``recv(65536)`` and parses a prefix."""
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path)
        big = {**PAYLOAD, "PADDING": "x" * 400_000}
        deliver(path, big)
        returned = future.result(timeout=10)
        assert returned["ANTHROPIC_API_KEY"] == SECRET_A
        assert returned["GEMINI_API_KEY"] == SECRET_G

    def test_non_ascii_json_escapes_in_values_survive_utf8_round_trip(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        path = short_dir / "keys.sock"
        tricky = {"ANTHROPIC_API_KEY": "sk-ant-ünïcode-☃-🔑", "GEMINI_API_KEY": SECRET_G}
        vault = KeyVault()
        future = start_receiver(pool, vault, path)
        deliver(path, json.dumps(tricky, ensure_ascii=False).encode("utf-8"), chunk_size=5)
        assert future.result(timeout=5)["ANTHROPIC_API_KEY"] == "sk-ant-ünïcode-☃-🔑"

    def test_keys_are_never_exported_to_the_process_environment_or_written_to_disk(
        self,
        pool: ThreadPoolExecutor,
        short_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An ``os.environ`` export would leak into every subprocess the server later spawns."""
        for name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
            monkeypatch.delenv(name, raising=False)
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path)
        deliver(path, PAYLOAD)
        future.result(timeout=5)

        assert "ANTHROPIC_API_KEY" not in os.environ
        assert "GEMINI_API_KEY" not in os.environ
        assert SECRET_A not in "\n".join(os.environ.values())
        assert SECRET_G not in "\n".join(os.environ.values())
        for root in (short_dir, tmp_path):
            for file in root.rglob("*"):
                if file.is_file():
                    blob = file.read_bytes()
                    assert SECRET_A.encode() not in blob, f"secret persisted in {file}"
                    assert SECRET_G.encode() not in blob, f"secret persisted in {file}"


# --------------------------------------------------------------------------------------------------
# exactly one connection
# --------------------------------------------------------------------------------------------------
class TestSingleConnection:
    def test_a_second_connection_attempt_after_handoff_fails_because_the_socket_is_gone(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path)
        deliver(path, PAYLOAD)
        future.result(timeout=5)

        late = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            with pytest.raises(FileNotFoundError):
                late.connect(str(path))
        finally:
            late.close()

    def test_rogue_client_queued_behind_the_launcher_can_never_replace_the_keys(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        """The legitimate launcher connects first and is mid-way through its payload when a rogue local
        process connects and sends *complete* poisoned keys.  Only the first connection may count."""
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path)

        legit = connect(path)
        raw = json.dumps(PAYLOAD).encode()
        half = len(raw) // 2
        legit.sendall(raw[:half])

        rogue = try_connect_once(path)  # None is fine: a socket already unlinked after accept()
        if rogue is not None:
            try:
                rogue.sendall(json.dumps({k: "ROGUE-" + v for k, v in PAYLOAD.items()}).encode())
                rogue.shutdown(socket.SHUT_WR)
            except OSError:
                pass  # listener closed on us - also an acceptable outcome
            finally:
                rogue.close()

        legit.sendall(raw[half:])
        legit.shutdown(socket.SHUT_WR)
        drain_until_closed(legit)
        legit.close()

        returned = future.result(timeout=5)
        assert returned["ANTHROPIC_API_KEY"] == SECRET_A
        assert returned["GEMINI_API_KEY"] == SECRET_G
        assert vault.get("ANTHROPIC_API_KEY") == SECRET_A
        assert not any("ROGUE" in str(v) for v in returned.values())
        assert gone(path)


# --------------------------------------------------------------------------------------------------
# bad payloads: the socket is still unlinked, the error is clean, nothing is retained
# --------------------------------------------------------------------------------------------------
BAD_PAYLOADS: dict[str, bytes | dict[str, Any]] = {
    "truncated-json": b'{"ANTHROPIC_API_KEY": "' + SECRET_A.encode() + b'", "GEMINI_API_KEY": "AIzaSyVAULT',
    "not-json-env-style": f"ANTHROPIC_API_KEY={SECRET_A}\nGEMINI_API_KEY={SECRET_G}\n".encode(),
    "json-array": json.dumps([SECRET_A, SECRET_G]).encode(),
    "json-string": json.dumps(SECRET_A).encode(),
    "json-null": b"null",
    "json-number": b"12345",
    "empty-payload": b"",
    "whitespace-only": b" \n\t ",
    "invalid-utf8": b'{"ANTHROPIC_API_KEY": "\xff\xfe' + SECRET_A.encode() + b'", "GEMINI_API_KEY": "x"}',
    "two-documents-trailing-garbage": json.dumps(PAYLOAD).encode() + b'{"ANTHROPIC_API_KEY": "evil"}',
    "non-string-value": {"ANTHROPIC_API_KEY": SECRET_A, "GEMINI_API_KEY": 12345},
    "null-value": {"ANTHROPIC_API_KEY": SECRET_A, "GEMINI_API_KEY": None},
    "nested-object-value": {"ANTHROPIC_API_KEY": {"value": SECRET_A}, "GEMINI_API_KEY": SECRET_G},
    "list-value": {"ANTHROPIC_API_KEY": [SECRET_A], "GEMINI_API_KEY": SECRET_G},
    "empty-string-value": {"ANTHROPIC_API_KEY": SECRET_A, "GEMINI_API_KEY": ""},
    "wrong-case-key-names": {"anthropic_api_key": SECRET_A, "gemini_api_key": SECRET_G},
    "missing-gemini-key": {"ANTHROPIC_API_KEY": SECRET_A},
    "empty-object": {},
}


class TestBadPayloads:
    @pytest.fixture(params=sorted(BAD_PAYLOADS), ids=lambda name: name)
    def failed_handoff(
        self, request: pytest.FixtureRequest, pool: ThreadPoolExecutor, short_dir: Path
    ) -> tuple[KeyVault, Path, BaseException]:
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path)
        deliver(path, BAD_PAYLOADS[request.param], tolerate_disconnect=True)
        error = future.exception(timeout=5)
        assert error is not None, "a bad payload must not be accepted"
        return vault, path, error

    def test_raises_keyvaulterror(self, failed_handoff: tuple[KeyVault, Path, BaseException]) -> None:
        _, _, error = failed_handoff
        assert isinstance(error, KeyVaultError)

    def test_socket_is_still_unlinked_in_the_finally_path(
        self, failed_handoff: tuple[KeyVault, Path, BaseException]
    ) -> None:
        _, path, _ = failed_handoff
        assert gone(path)

    def test_nothing_is_retained_not_even_the_valid_looking_half(
        self, failed_handoff: tuple[KeyVault, Path, BaseException]
    ) -> None:
        vault, _, _ = failed_handoff
        for name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY", "anthropic_api_key"):
            assert vault.get(name) is None

    def test_error_message_repr_chain_and_traceback_contain_no_secret_value(
        self, failed_handoff: tuple[KeyVault, Path, BaseException]
    ) -> None:
        _, _, error = failed_handoff
        blob = "\n".join(
            [
                str(error),
                repr(error),
                "".join(traceback.format_exception(error)),
                repr(error.args),
                repr(error.__cause__),
            ]
        )
        assert "VAULTSECRET" not in blob
        assert SECRET_A not in blob
        assert SECRET_G not in blob
        assert error.__cause__ is None, "chaining the JSONDecodeError would retain the whole document"


class TestRequiredKeyValidation:
    def test_error_names_the_missing_key_but_never_a_value(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path)
        deliver(path, {"ANTHROPIC_API_KEY": SECRET_A}, tolerate_disconnect=True)
        error = future.exception(timeout=5)
        assert isinstance(error, KeyVaultError)
        assert "GEMINI_API_KEY" in str(error), "the operator needs to know which key was missing"
        assert SECRET_A not in str(error)
        assert vault.get("ANTHROPIC_API_KEY") is None

    def test_every_required_key_must_be_present_not_just_one(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        path = short_dir / "keys.sock"
        vault = KeyVault()
        required = {"ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"}
        future = start_receiver(pool, vault, path, required=required)
        deliver(path, PAYLOAD, tolerate_disconnect=True)  # OPENROUTER missing
        error = future.exception(timeout=5)
        assert isinstance(error, KeyVaultError)
        assert "OPENROUTER_API_KEY" in str(error)
        assert gone(path)

    def test_a_failed_handoff_leaves_no_files_and_no_env_vars(
        self, pool: ThreadPoolExecutor, short_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path)
        deliver(path, b'{"ANTHROPIC_API_KEY": "' + SECRET_A.encode() + b'", "GEMINI_API_KEY": ', tolerate_disconnect=True)
        assert isinstance(future.exception(timeout=5), KeyVaultError)
        assert list(short_dir.iterdir()) == []
        assert "ANTHROPIC_API_KEY" not in os.environ


# --------------------------------------------------------------------------------------------------
# timeouts
# --------------------------------------------------------------------------------------------------
class TestTimeouts:
    def test_no_launcher_ever_connects_socket_is_unlinked_and_error_is_raised(self, short_dir: Path) -> None:
        path = short_dir / "keys.sock"
        vault = KeyVault()
        started = time.monotonic()
        with pytest.raises(KeyVaultError, match=r"(?i)time"):
            vault.start_unix_socket_receiver(socket_path=path, required_keys=set(REQUIRED), timeout_s=0.25)
        elapsed = time.monotonic() - started

        assert 0.15 <= elapsed < 3.0, f"waited {elapsed:.2f}s for a 0.25s timeout"
        assert gone(path)
        assert list(short_dir.iterdir()) == []
        assert vault.get("ANTHROPIC_API_KEY") is None

    def test_launcher_connects_but_never_finishes_partial_payload_is_discarded(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path, timeout_s=0.5)
        stalled = connect(path)
        try:
            stalled.sendall(b'{"ANTHROPIC_API_KEY": "' + SECRET_A.encode() + b'", "GEMINI_API')
            started = time.monotonic()
            error = future.exception(timeout=5)
            elapsed = time.monotonic() - started
        finally:
            stalled.close()
        assert isinstance(error, KeyVaultError)
        assert elapsed < 3.0
        assert SECRET_A not in str(error)
        assert gone(path)
        assert vault.get("ANTHROPIC_API_KEY") is None

    def test_timeout_is_a_total_deadline_a_slow_drip_client_cannot_extend_it(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        """A per-``recv`` timeout is reset by every byte, so a client dripping one byte every 40ms would
        hold the one-shot socket open for as long as it likes.  The deadline must be absolute."""
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path, timeout_s=0.4)
        stop = threading.Event()
        raw = json.dumps({**PAYLOAD, "PADDING": "p" * 200}).encode()

        def drip() -> None:
            sock = connect(path)
            try:
                for i in range(len(raw)):
                    if stop.is_set():
                        break
                    sock.sendall(raw[i : i + 1])
                    time.sleep(0.04)
            except OSError:
                pass
            finally:
                sock.close()

        dripper = threading.Thread(target=drip, daemon=True)
        dripper.start()
        started = time.monotonic()
        try:
            error = future.exception(timeout=6)
            elapsed = time.monotonic() - started
        finally:
            stop.set()
            dripper.join(timeout=2)
        assert isinstance(error, KeyVaultError)
        assert elapsed < 2.5, f"drip client stretched a 0.4s deadline to {elapsed:.2f}s"
        assert gone(path)
        assert vault.get("ANTHROPIC_API_KEY") is None

    def test_a_timed_out_receiver_leaves_the_path_reusable_for_a_fresh_attempt(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        path = short_dir / "keys.sock"
        with pytest.raises(KeyVaultError):
            KeyVault().start_unix_socket_receiver(
                socket_path=path, required_keys=set(REQUIRED), timeout_s=0.1
            )
        vault = KeyVault()
        future = start_receiver(pool, vault, path)
        deliver(path, PAYLOAD)
        assert future.result(timeout=5)["ANTHROPIC_API_KEY"] == SECRET_A


# --------------------------------------------------------------------------------------------------
# pre-existing filesystem objects at the rendezvous path
# --------------------------------------------------------------------------------------------------
class TestOccupiedPath:
    def test_stale_socket_from_a_crashed_previous_run_is_replaced(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        path = short_dir / "keys.sock"
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(str(path))
        dead.close()  # closing does not unlink: a dead socket inode is left behind
        assert os.path.lexists(path)

        vault = KeyVault()
        future = start_receiver(pool, vault, path)
        deliver(path, PAYLOAD)
        assert future.result(timeout=5)["GEMINI_API_KEY"] == SECRET_G
        assert gone(path)

    @pytest.mark.parametrize("kind", ["regular-file", "symlink-to-file", "directory"])
    def test_something_that_is_not_a_socket_is_never_deleted_and_the_call_fails_cleanly(
        self, short_dir: Path, kind: str
    ) -> None:
        """The ``finally: unlink`` must never destroy an unrelated file the operator pointed us at."""
        path = short_dir / "keys.sock"
        victim = short_dir / "victim.txt"
        victim.write_text("precious")
        if kind == "regular-file":
            path.write_text("precious")
            victim = path
        elif kind == "symlink-to-file":
            path.symlink_to(victim)
        else:
            path.mkdir()
            (path / "inner.txt").write_text("precious")

        with pytest.raises(KeyVaultError):
            KeyVault().start_unix_socket_receiver(
                socket_path=path, required_keys=set(REQUIRED), timeout_s=0.3
            )

        assert os.path.lexists(path), "the operator's path was removed"
        assert victim.read_text() == "precious"
        if kind == "directory":
            assert (path / "inner.txt").read_text() == "precious"
        if kind == "symlink-to-file":
            assert path.is_symlink()


# --------------------------------------------------------------------------------------------------
# secrecy of the object itself and of everything it logs
# --------------------------------------------------------------------------------------------------
class TestSecrecy:
    def test_repr_and_str_never_expose_secret_values_before_or_after_loading(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        path = short_dir / "keys.sock"
        vault = KeyVault()
        before = rendered(vault)
        future = start_receiver(pool, vault, path)
        deliver(path, PAYLOAD)
        future.result(timeout=5)
        after = rendered(vault)

        for text in before + after:
            assert SECRET_A not in text
            assert SECRET_G not in text
            assert "VAULTSECRET" not in text
            assert "sk-ant" not in text
            assert "AIza" not in text

    def test_repr_does_not_expose_secrets_even_after_a_failed_handoff(
        self, pool: ThreadPoolExecutor, short_dir: Path
    ) -> None:
        path = short_dir / "keys.sock"
        vault = KeyVault()
        future = start_receiver(pool, vault, path)
        deliver(path, {"ANTHROPIC_API_KEY": SECRET_A}, tolerate_disconnect=True)
        assert isinstance(future.exception(timeout=5), KeyVaultError)
        assert all(SECRET_A not in text for text in rendered(vault))

    def test_logs_and_stdio_never_contain_key_material_on_success_or_failure(
        self,
        pool: ThreadPoolExecutor,
        short_dir: Path,
        caplog: pytest.LogCaptureFixture,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        caplog.set_level(logging.DEBUG)
        ok_path = short_dir / "ok.sock"
        ok_vault = KeyVault()
        future = start_receiver(pool, ok_vault, ok_path)
        deliver(ok_path, PAYLOAD)
        future.result(timeout=5)

        bad_path = short_dir / "bad.sock"
        bad_vault = KeyVault()
        future = start_receiver(pool, bad_vault, bad_path)
        deliver(bad_path, b'{"ANTHROPIC_API_KEY": "' + SECRET_A.encode() + b'", ', tolerate_disconnect=True)
        assert isinstance(future.exception(timeout=5), KeyVaultError)

        captured = capfd.readouterr()
        haystack = "\n".join([all_log_text(caplog.records), captured.out, captured.err])
        assert "VAULTSECRET" not in haystack
        assert SECRET_A not in haystack
        assert SECRET_G not in haystack
