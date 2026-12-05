"""In-container key-vault Unix socket sender and shell hand-off command builder.

Provider API keys are never written to disk or placed in container env/argv.
The Mac launcher pipes a JSON object `{key_env: value}` built directly from the host shell
environment into `docker exec -i <server>` which forwards stdin over the server's one-shot
`0600` AF_UNIX socket.
"""
from __future__ import annotations

import re
import shlex
import socket
import sys
from collections.abc import Sequence
from pathlib import Path

DEFAULT_VAULT_SOCKET = "/run/board-harness/keys.sock"
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Portable POSIX awk script that serializes ENVIRON[k] for each ARGV[1..N] into a valid JSON object.
# Uses a character-by-character escape loop (no gsub backslash pitfalls across BSD/GNU awk) and
# contains no single quotes so it embeds cleanly inside single-quoted POSIX `sh` strings.
_AWK_JSON_ENV_SCRIPT = (
    'function esc(s, out, i, c){'
    'out="";'
    'for(i=1;i<=length(s);i++){'
    'c=substr(s,i,1);'
    'if(c=="\\\\") out=out "\\\\\\\\";'
    'else if(c=="\\"") out=out "\\\\\\"";'
    'else if(c=="\\n") out=out "\\\\n";'
    'else if(c=="\\r") out=out "\\\\r";'
    'else if(c=="\\t") out=out "\\\\t";'
    'else out=out c;'
    '}'
    'return out;'
    '} '
    'BEGIN{'
    'printf "{";'
    'for(i=1;i<ARGC;i++){'
    'k=ARGV[i];'
    'printf "%s\\"%s\\":\\"%s\\"", (i>1?",":""), k, esc(ENVIRON[k]);'
    '}'
    'printf "}\\n";'
    'exit 0;'
    '}'
)

# Stdlib-only Python snippet executed inside the server container via `docker exec -i`.
# Contains no single quotes or newlines and requires no third-party packages.
_INLINE_UNIX_SENDER = (
    "import socket,sys;"
    "d=sys.stdin.buffer.read();"
    "s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);"
    "s.settimeout(5.0);"
    "s.connect(sys.argv[1]);"
    "s.sendall(d);"
    "s.shutdown(socket.SHUT_WR);"
    "s.close()"
)


def send_payload_to_unix_socket(
    socket_path: str | Path,
    payload: bytes,
    *,
    connect_timeout_s: float = 5.0,
) -> None:
    """Connect to the server's one-shot AF_UNIX key-vault socket and write *payload*."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(connect_timeout_s)
    try:
        sock.connect(str(socket_path))
        sock.sendall(payload)
        sock.shutdown(socket.SHUT_WR)
    finally:
        sock.close()


def send_stdin_to_socket(socket_path: str | Path) -> int:
    """Read raw UTF-8 JSON bytes from stdin and deliver them to *socket_path*."""
    payload = sys.stdin.buffer.read()
    if not payload.strip():
        sys.stderr.write("error: empty key payload on stdin\n")
        return 1
    try:
        send_payload_to_unix_socket(socket_path, payload)
    except OSError as exc:
        sys.stderr.write(f"error: could not deliver keys to {socket_path}: {exc.strerror or type(exc).__name__}\n")
        return 1
    return 0


def build_key_handoff_command(
    *,
    server_container: str,
    key_envs: Sequence[str],
    socket_path: str = DEFAULT_VAULT_SOCKET,
    max_attempts: int = 30,
    retry_delay_s: float = 0.5,
) -> str:
    """Emit a single-line POSIX `sh` command that pipes host env keys into `docker exec -i` with retries.

    Never embeds secret values in the command string and never touches disk.
    """
    if not key_envs:
        raise ValueError("key_envs must contain at least one provider key variable name.")
    for name in key_envs:
        if not _ENV_NAME_RE.fullmatch(name):
            raise ValueError(f"Invalid environment variable name: {name!r}")
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1.")

    awk_args = " ".join(shlex.quote(k) for k in key_envs)
    awk_cmd = f"awk {shlex.quote(_AWK_JSON_ENV_SCRIPT)} {awk_args}"
    exec_cmd = shlex.join(
        [
            "docker",
            "exec",
            "-i",
            server_container,
            "python3",
            "-c",
            _INLINE_UNIX_SENDER,
            socket_path,
        ]
    )
    err_msg = f"error: failed to deliver API keys to server socket {socket_path} after {max_attempts} attempts"
    return (
        f"_bh_i=0 ; "
        f"while [ $_bh_i -lt {max_attempts} ] ; do "
        f"{awk_cmd} | {exec_cmd} && break ; "
        f"_bh_i=$((_bh_i + 1)) ; "
        f"sleep {retry_delay_s:g} ; "
        f"done ; "
        f"[ $_bh_i -lt {max_attempts} ] || "
        f"{{ echo {shlex.quote(err_msg)} >&2 ; exit 1 ; }}"
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for delivering stdin JSON into an AF_UNIX key socket."""
    args = list(sys.argv[1:] if argv is None else argv)
    socket_path = args[0] if args else DEFAULT_VAULT_SOCKET
    return send_stdin_to_socket(socket_path)


if __name__ == "__main__":
    sys.exit(main())
