"""Docker lifecycle command planner (`start`, `resume`, `stop`, `restart`, `open`, `delete`).

Runs inside the short-lived helper container on the Mac (or directly in unit tests) and emits
single-line `shlex.quote`-escaped POSIX `sh` / `docker` commands for the thin shell launcher.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import secrets
import shlex
import sqlite3
import sys
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from board_harness.core.catalog import ResolvedAgentModel, load_catalog
from board_harness.core.config import HarnessConfig, load_config
from board_harness.core.models import LauncherPlan
from board_harness.core.names import draw_agent_names
from board_harness.launcher.key_sender import DEFAULT_VAULT_SOCKET, build_key_handoff_command

INTERNAL_SERVER_PORT = 8080
SERVER_NETWORK_ALIAS = "board-server"
MANIFEST_FILENAME = ".launcher.json"
SERVER_CONFIG_FILENAME = ".harness-config.toml"

_PROVIDER_KEY_FALLBACK: dict[str, str] = {
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}


@dataclass(frozen=True)
class _StoredAgent:
    name: str
    model_alias: str
    reasoning_effort: str
    key_env: str


@dataclass(frozen=True)
class _SessionRecord:
    session_id: str
    network_mode: str
    agents: list[_StoredAgent]


def _sanitize_docker_slug(session_id: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_.-]+", "-", session_id).strip("-.")
    if not slug:
        raise ValueError(f"Invalid session_id {session_id!r}: cannot build Docker resource names.")
    return slug


def server_container_name(session_id: str) -> str:
    return f"bh-{_sanitize_docker_slug(session_id)}-server"


def agent_container_name(session_id: str, agent_name: str) -> str:
    return f"bh-{_sanitize_docker_slug(session_id)}-agent-{agent_name}"


def egress_network_name(session_id: str) -> str:
    return f"bh-{_sanitize_docker_slug(session_id)}-egress"


def agent_network_name(session_id: str, agent_name: str) -> str:
    return f"bh-{_sanitize_docker_slug(session_id)}-net-{agent_name}"


def _encode_printf_format(raw: bytes) -> str:
    """Encode arbitrary bytes into a single-line POSIX `printf` format string (no single quotes or CR/LF)."""
    chunks: list[str] = []
    for b in raw:
        if b == 0x25:  # '%'
            chunks.append("%%")
        elif 0x20 <= b <= 0x7E and b not in (0x5C, 0x27):  # printable ASCII except '\' and "'"
            chunks.append(chr(b))
        else:
            chunks.append(f"\\{b:03o}")
    return "".join(chunks)


def _write_bytes_command(target_path: str, raw: bytes) -> str:
    fmt = _encode_printf_format(raw)
    return f"printf -- {shlex.quote(fmt)} > {shlex.quote(target_path)}"


def _normalize_session_dir_str(session_dir: Path | str) -> str:
    text = str(session_dir)
    if text != "/":
        text = text.rstrip("/")
    return text or "/"


def _check_no_live_session(live_server_containers: Sequence[str]) -> None:
    live = [c.strip() for c in live_server_containers if c and c.strip()]
    if live:
        raise ValueError(
            f"Another board-harness session is already running ({', '.join(live)}). "
            f"Stop it before starting or resuming a session."
        )


def _check_required_keys(required_key_envs: Sequence[str], env: Mapping[str, str]) -> None:
    missing = [k for k in required_key_envs if not str(env.get(k) or "").strip()]
    if missing:
        raise ValueError(
            f"Missing required provider API key environment variable(s): {', '.join(missing)}"
        )


def _load_session_record(session_dir: Path | str) -> _SessionRecord:
    base = Path(session_dir)
    db_path = base / "state.db"
    manifest_path = base / MANIFEST_FILENAME

    if db_path.is_file():
        catalog = load_catalog()
        try:
            db_uri = f"file:{urllib.parse.quote(str(db_path), safe='/')}?mode=ro&immutable=1"
            conn = sqlite3.connect(db_uri, uri=True)
            conn.row_factory = sqlite3.Row
            try:
                meta = conn.execute(
                    "SELECT session_id, network_mode FROM session_meta WHERE id = 1"
                ).fetchone()
                if meta is None:
                    raise ValueError(f"Session database at {db_path} has no session_meta row.")
                rows = conn.execute(
                    "SELECT name, model_alias, reasoning_effort, provider_route FROM agents ORDER BY rowid"
                ).fetchall()
            finally:
                conn.close()
        except (sqlite3.Error, ValueError):
            if not manifest_path.is_file():
                raise
        else:
            agents = []
            for row in rows:
                alias = str(row["model_alias"])
                effort = str(row["reasoning_effort"])
                provider_route = str(row["provider_route"])
                try:
                    key_env = catalog.resolve(alias, effort).key_env
                except ValueError:
                    key_env = _PROVIDER_KEY_FALLBACK.get(provider_route, "")
                    if not key_env:
                        raise
                agents.append(
                    _StoredAgent(
                        name=str(row["name"]),
                        model_alias=alias,
                        reasoning_effort=effort,
                        key_env=key_env,
                    )
                )
            return _SessionRecord(
                session_id=str(meta["session_id"]),
                network_mode=str(meta["network_mode"]),
                agents=agents,
            )

    if manifest_path.is_file():
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        agents = [
            _StoredAgent(
                name=str(item["name"]),
                model_alias=str(item["model_alias"]),
                reasoning_effort=str(item["reasoning_effort"]),
                key_env=str(item["key_env"]),
            )
            for item in data.get("agents", [])
        ]
        return _SessionRecord(
            session_id=str(data["session_id"]),
            network_mode=str(data.get("network_mode", "open")),
            agents=agents,
        )

    raise ValueError(f"Not a board-harness session directory (no state.db or {MANIFEST_FILENAME}): {session_dir}")


def _serialize_server_config_toml(cfg: HarnessConfig) -> bytes:
    """Serialize resolved server-side HarnessConfig fields to TOML inside the session mount."""
    ignored_list = ", ".join(json.dumps(str(d)) for d in cfg.ignored_dirs)
    lines = [
        f"spend_alert_step_usd = {cfg.spend_alert_step_usd}",
        f"max_shared_file_bytes = {cfg.max_shared_file_bytes}",
        f"ignored_dirs = [{ignored_list}]",
        f"sse_stdout_ring_bytes = {cfg.sse_stdout_ring_bytes}",
        f"heartbeat_timeout_s = {cfg.heartbeat_timeout_s}",
        f"sleep_jump_grace_s = {cfg.sleep_jump_grace_s}",
        f"shared_poll_interval_s = {cfg.shared_poll_interval_s}",
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _build_server_run_command(
    *,
    session_id: str,
    session_dir_str: str,
    network_mode: str,
    cfg: HarnessConfig,
    problem_filename: str | None = None,
    resume: bool = False,
) -> str:
    server_ctr = server_container_name(session_id)
    egress_net = egress_network_name(session_id)
    publish = (
        f"127.0.0.1:{cfg.server_port}:{INTERNAL_SERVER_PORT}"
        if cfg.server_port
        else f"127.0.0.1::{INTERNAL_SERVER_PORT}"
    )
    argv = [
        "docker",
        "run",
        "-d",
        "--rm",
        "--name",
        server_ctr,
        "--network",
        egress_net,
        "--label",
        f"board-harness.session={session_id}",
        "--label",
        "board-harness.role=server",
        "-p",
        publish,
        "-v",
        f"{session_dir_str}:/session",
        "-e",
        "BOARD_SESSION_DIR=/session",
        "-e",
        f"BOARD_HARNESS_CONFIG=/session/{SERVER_CONFIG_FILENAME}",
        "-e",
        f"BOARD_SESSION_ID={session_id}",
        "-e",
        f"BOARD_NETWORK_MODE={network_mode}",
        "-e",
        f"BOARD_PUBLIC_PORT={cfg.server_port}",
        "-e",
        f"BOARD_VAULT_SOCKET={DEFAULT_VAULT_SOCKET}",
    ]
    if problem_filename:
        argv.extend(["-e", f"BOARD_PROBLEM_FILE=/session/shared/{problem_filename}"])
    if resume:
        argv.extend(["-e", "BOARD_RESUME=1"])
    argv.append(cfg.server_image)
    return shlex.join(argv)


def _build_sentinel_commands(
    *,
    session_dir_str: str,
    server_ctr: str,
    sentinel_nonce: str,
) -> list[str]:
    sentinel_name = f".bh-sentinel-{sentinel_nonce}"
    host_sentinel = f"{session_dir_str}/{sentinel_name}"
    container_sentinel = f"/session/{sentinel_name}"
    err_msg = (
        "error: mount preflight failed — server container cannot see sentinel in session folder "
        "(check Docker Desktop File Sharing / shared paths)"
    )
    write_cmd = _write_bytes_command(host_sentinel, f"{sentinel_nonce}\n".encode())
    verify_cmd = (
        f"_bh_got=$(docker exec {shlex.quote(server_ctr)} cat {shlex.quote(container_sentinel)} 2>/dev/null) "
        f'&& [ "$_bh_got" = {shlex.quote(sentinel_nonce)} ] '
        f"|| {{ echo {shlex.quote(err_msg)} >&2 ; exit 2 ; }}"
    )
    cleanup_cmd = f"rm -f {shlex.quote(host_sentinel)}"
    return [write_cmd, verify_cmd, cleanup_cmd]


def _build_session_banner_command(session_id: str, session_dir_str: str) -> str:
    """Emit a single-line command that prints the session id and host session folder."""
    return shlex.join(["printf", "Session: %s\\nFolder: %s\\n", session_id, session_dir_str])


def _build_open_browser_command(
    server_ctr: str,
    *,
    wait_ready: bool = False,
) -> str:
    """Emit a single-line POSIX command that mints a page link, prints it, and opens the browser."""
    exec_open = shlex.join(["docker", "exec", server_ctr, "board-harness-cli", "open"])
    port_cmd = shlex.join(["docker", "port", server_ctr, f"{INTERNAL_SERVER_PORT}/tcp"])
    if wait_ready:
        warn_msg = "warning: web UI link not ready yet; run board-harness open once ready"
        return (
            f'_bh_i=0 ; _bh_url="" ; '
            f'while [ $_bh_i -lt 20 ] ; do '
            f'_bh_url=$({exec_open} 2>/dev/null) && [ -n "$_bh_url" ] && break ; '
            f'_bh_i=$((_bh_i + 1)) ; sleep 0.25 ; '
            f'done ; '
            f'if [ -n "$_bh_url" ] ; then '
            f'_bh_hp=$({port_cmd} 2>/dev/null | head -n 1 | awk -F: \'{{print $NF}}\') ; '
            f'case "$_bh_hp" in ""|*[!0-9]*) ;; *) _bh_rest="${{_bh_url#*://}}" ; '
            f'_bh_url="http://localhost:${{_bh_hp}}/${{_bh_rest#*/}}" ;; esac ; '
            f'printf \'URL: %s\\n\' "$_bh_url" ; '
            f'if [ "${{BOARD_HARNESS_NO_OPEN:-0}}" != "1" ] ; then '
            f'open "$_bh_url" >/dev/null 2>&1 || true ; fi ; '
            f'else printf \'%s\\n\' {shlex.quote(warn_msg)} >&2 ; fi'
        )
    return (
        f'_bh_url=$({exec_open}) && [ -n "$_bh_url" ] && '
        f'_bh_hp=$({port_cmd} 2>/dev/null | head -n 1 | awk -F: \'{{print $NF}}\') && '
        f'case "$_bh_hp" in ""|*[!0-9]*) ;; *) _bh_rest="${{_bh_url#*://}}"; '
        f'_bh_url="http://localhost:${{_bh_hp}}/${{_bh_rest#*/}}" ;; esac && '
        f'printf \'%s\\n\' "$_bh_url" && '
        f'if [ "${{BOARD_HARNESS_NO_OPEN:-0}}" != "1" ]; then open "$_bh_url"; fi'
    )


def plan_start(
    *,
    session_dir: Path | str | None = None,
    session_id: str | None = None,
    models: Sequence[str] | None = None,
    network_mode: str = "open",
    problem_text: str | None = None,
    problem_path: Path | str | None = None,
    starting_files: Sequence[Path | str] = (),
    env: Mapping[str, str],
    live_server_containers: Sequence[str] = (),
    config: HarnessConfig | None = None,
    rng: random.Random | None = None,
    open_browser: bool = True,
) -> LauncherPlan:
    """Plan a full session start (pure: never mutates disk or invokes Docker)."""
    cfg = config or HarnessConfig()

    if network_mode not in ("open", "closed"):
        raise ValueError(f"Invalid network_mode {network_mode!r}: expected 'open' or 'closed'.")

    has_text = problem_text is not None
    has_path = problem_path is not None
    if has_text == has_path:
        raise ValueError("Exactly one of problem_text or problem_path must be provided.")

    _check_no_live_session(live_server_containers)

    catalog = load_catalog()
    resolved_models: list[ResolvedAgentModel] = catalog.resolve_lineup(list(models) if models else None)
    agent_names = draw_agent_names(len(resolved_models), rng=rng)
    roster = list(zip(agent_names, resolved_models, strict=True))

    required_key_envs = sorted({m.key_env for m in resolved_models})
    _check_required_keys(required_key_envs, env)

    sid = session_id or f"bh{secrets.token_hex(4)}"
    _sanitize_docker_slug(sid)
    session_dir_str = (
        _normalize_session_dir_str(cfg.sessions_base_dir / sid)
        if session_dir is None
        else _normalize_session_dir_str(session_dir)
    )
    shared_dir_str = f"{session_dir_str}/shared"
    store_dir_str = f"{session_dir_str}/store"
    transcript_dirs = {name: f"{session_dir_str}/transcripts/{name}" for name in agent_names}

    commands: list[str] = []

    # 1. Create session directories before copying files or binding mounts.
    commands.append(
        shlex.join(["mkdir", "-p", session_dir_str, shared_dir_str, store_dir_str, *transcript_dirs.values()])
    )

    # 2. Copy/write problem statement and any starting files directly into /shared on the Mac.
    if problem_path is not None:
        src_problem = _normalize_session_dir_str(problem_path)
        problem_filename = Path(src_problem).name
        commands.append(shlex.join(["cp", "-R", src_problem, shared_dir_str]))
    else:
        assert problem_text is not None
        problem_filename = "problem.md"
        commands.append(_write_bytes_command(f"{shared_dir_str}/{problem_filename}", problem_text.encode("utf-8")))

    for starting_file in starting_files:
        src = _normalize_session_dir_str(starting_file)
        commands.append(shlex.join(["cp", "-R", src, shared_dir_str]))

    # 3. Generate per-agent proxy tokens (only SHA-256 hashes go in the manifest; raw tokens stay strictly in agent container envs).
    agent_tokens = {name: secrets.token_urlsafe(24) for name, _ in roster}
    manifest = {
        "session_id": sid,
        "network_mode": network_mode,
        "problem_file": problem_filename,
        "host_shared_path": shared_dir_str,
        "agents": [
            {
                "name": name,
                "model_alias": model.model_alias,
                "reasoning_effort": model.reasoning_effort,
                "key_env": model.key_env,
                "token_hash": hashlib.sha256(agent_tokens[name].encode("utf-8")).hexdigest(),
            }
            for name, model in roster
        ],
    }
    commands.append(
        _write_bytes_command(
            f"{session_dir_str}/{MANIFEST_FILENAME}",
            (json.dumps(manifest, indent=2) + "\n").encode("utf-8"),
        )
    )
    commands.append(
        _write_bytes_command(
            f"{session_dir_str}/{SERVER_CONFIG_FILENAME}",
            _serialize_server_config_toml(cfg),
        )
    )

    # 4. Create server egress network and dedicated per-agent networks.
    egress_net = egress_network_name(sid)
    commands.append(
        shlex.join(
            [
                "docker",
                "network",
                "create",
                "--label",
                f"board-harness.session={sid}",
                "--label",
                "board-harness.role=egress",
                egress_net,
            ]
        )
    )
    for name in agent_names:
        net_argv = ["docker", "network", "create"]
        if network_mode == "closed":
            net_argv.append("--internal")
        net_argv.extend(
            [
                "--label",
                f"board-harness.session={sid}",
                "--label",
                "board-harness.role=agent-net",
                "--label",
                f"board-harness.agent={name}",
                agent_network_name(sid, name),
            ]
        )
        commands.append(shlex.join(net_argv))

    # 5. Create agent containers (stopped; --restart=no; resource caps; only /shared & own transcript).
    for name, model in roster:
        token = agent_tokens[name]
        others = ",".join(peer for peer in agent_names if peer != name)
        commands.append(
            shlex.join(
                [
                    "docker",
                    "create",
                    "--name",
                    agent_container_name(sid, name),
                    "--restart=no",
                    "--memory",
                    cfg.memory_limit,
                    "--cpus",
                    str(cfg.cpus),
                    "--pids-limit",
                    str(cfg.pids_limit),
                    "--network",
                    agent_network_name(sid, name),
                    "--label",
                    f"board-harness.session={sid}",
                    "--label",
                    "board-harness.role=agent",
                    "--label",
                    f"board-harness.agent={name}",
                    "-v",
                    f"{shared_dir_str}:/shared",
                    "-v",
                    f"{transcript_dirs[name]}:/freehand",
                    "-e",
                    f"BOARD_SERVER_URL=http://{SERVER_NETWORK_ALIAS}:{INTERNAL_SERVER_PORT}",
                    "-e",
                    f"BOARD_PROXY_TOKEN={token}",
                    "-e",
                    f"BOARD_AGENT_NAME={name}",
                    "-e",
                    f"BOARD_OTHER_AGENTS={others}",
                    "-e",
                    f"BOARD_MODEL={model.model_alias}@{model.reasoning_effort}",
                    cfg.agent_image,
                ]
            )
        )

    # 6. Start detached server container (--rm) on its egress network, then join every agent network.
    server_ctr = server_container_name(sid)
    commands.append(
        _build_server_run_command(
            session_id=sid,
            session_dir_str=session_dir_str,
            network_mode=network_mode,
            cfg=cfg,
            problem_filename=problem_filename,
        )
    )
    for name in agent_names:
        commands.append(
            shlex.join(
                [
                    "docker",
                    "network",
                    "connect",
                    "--alias",
                    SERVER_NETWORK_ALIAS,
                    agent_network_name(sid, name),
                    server_ctr,
                ]
            )
        )

    # 7. Mount preflight sentinel check before sending API keys or starting any agent.
    sentinel_nonce = secrets.token_urlsafe(24)
    commands.extend(
        _build_sentinel_commands(
            session_dir_str=session_dir_str,
            server_ctr=server_ctr,
            sentinel_nonce=sentinel_nonce,
        )
    )

    # 8. One-shot API key hand-off via `docker exec -i` into server memory.
    commands.append(
        build_key_handoff_command(
            server_container=server_ctr,
            key_envs=required_key_envs,
            socket_path=DEFAULT_VAULT_SOCKET,
        )
    )

    # 9. Start all agent containers only after server is up, mount verified, and keys delivered.
    for name in agent_names:
        commands.append(shlex.join(["docker", "start", agent_container_name(sid, name)]))

    # 10. Report session location and (unless opted out) open the web UI.
    commands.append(_build_session_banner_command(sid, session_dir_str))
    if open_browser:
        commands.append(_build_open_browser_command(server_ctr, wait_ready=True))

    return LauncherPlan(
        action="start",
        session_id=sid,
        session_dir=session_dir_str,
        commands=commands,
        required_key_envs=required_key_envs,
        sentinel_nonce=sentinel_nonce,
    )


def plan_resume(
    *,
    session_dir: Path | str,
    env: Mapping[str, str],
    live_server_containers: Sequence[str] = (),
    config: HarnessConfig | None = None,
    host_session_dir: Path | str | None = None,
    open_browser: bool = True,
) -> LauncherPlan:
    """Plan resuming a stopped session without recreating existing agent containers."""
    cfg = config or HarnessConfig()
    _check_no_live_session(live_server_containers)

    record = _load_session_record(session_dir)
    if not record.agents:
        raise ValueError(f"Session {record.session_id!r} has no recorded agents.")

    required_key_envs = sorted({agent.key_env for agent in record.agents})
    _check_required_keys(required_key_envs, env)

    sid = record.session_id
    session_dir_str = _normalize_session_dir_str(
        host_session_dir if host_session_dir is not None else session_dir
    )
    server_ctr = server_container_name(sid)

    commands: list[str] = []

    # 0. Persist resolved server-side config inside the session folder before booting the server.
    commands.append(
        _write_bytes_command(
            f"{session_dir_str}/{SERVER_CONFIG_FILENAME}",
            _serialize_server_config_toml(cfg),
        )
    )

    # 1. Start a fresh detached server container (--rm) and attach it to existing per-agent networks.
    commands.append(
        _build_server_run_command(
            session_id=sid,
            session_dir_str=session_dir_str,
            network_mode=record.network_mode,
            cfg=cfg,
            resume=True,
        )
    )
    for agent in record.agents:
        commands.append(
            shlex.join(
                [
                    "docker",
                    "network",
                    "connect",
                    "--alias",
                    SERVER_NETWORK_ALIAS,
                    agent_network_name(sid, agent.name),
                    server_ctr,
                ]
            )
        )

    # 2. Fresh mount preflight sentinel check.
    sentinel_nonce = secrets.token_urlsafe(24)
    commands.extend(
        _build_sentinel_commands(
            session_dir_str=session_dir_str,
            server_ctr=server_ctr,
            sentinel_nonce=sentinel_nonce,
        )
    )

    # 3. Deliver required API keys via `docker exec -i`.
    commands.append(
        build_key_handoff_command(
            server_container=server_ctr,
            key_envs=required_key_envs,
            socket_path=DEFAULT_VAULT_SOCKET,
        )
    )

    # 4. Start existing agent containers (preserving installed packages & transcripts).
    for agent in record.agents:
        commands.append(shlex.join(["docker", "start", agent_container_name(sid, agent.name)]))

    # 5. Report session location and (unless opted out) open the web UI.
    commands.append(_build_session_banner_command(sid, session_dir_str))
    if open_browser:
        commands.append(_build_open_browser_command(server_ctr, wait_ready=True))

    return LauncherPlan(
        action="resume",
        session_id=sid,
        session_dir=session_dir_str,
        commands=commands,
        required_key_envs=required_key_envs,
        sentinel_nonce=sentinel_nonce,
    )


def plan_stop(
    *,
    session_dir: Path | str,
    config: HarnessConfig | None = None,
) -> LauncherPlan:
    """Plan an idempotent stop of all agent containers and the server container."""
    _ = config
    record = _load_session_record(session_dir)
    sid = record.session_id
    session_dir_str = _normalize_session_dir_str(session_dir)

    commands: list[str] = []
    for agent in record.agents:
        ctr = agent_container_name(sid, agent.name)
        commands.append(f"{shlex.join(['docker', 'stop', ctr])} 2>/dev/null || true")
    server_ctr = server_container_name(sid)
    commands.append(f"{shlex.join(['docker', 'stop', server_ctr])} 2>/dev/null || true")

    return LauncherPlan(
        action="stop",
        session_id=sid,
        session_dir=session_dir_str,
        commands=commands,
    )


def plan_restart(
    *,
    session_dir: Path | str,
    agent_name: str,
    config: HarnessConfig | None = None,
) -> LauncherPlan:
    """Plan restarting a single failed agent (starting its container if dead, and notifying the server)."""
    _ = config
    record = _load_session_record(session_dir)
    sid = record.session_id
    session_dir_str = _normalize_session_dir_str(session_dir)

    known_names = {agent.name for agent in record.agents}
    if agent_name not in known_names:
        raise ValueError(
            f"Unknown agent {agent_name!r} in session {sid!r}. "
            f"Known agents: {', '.join(sorted(known_names))}"
        )

    agent_ctr = agent_container_name(sid, agent_name)
    server_ctr = server_container_name(sid)
    commands = [
        shlex.join(["docker", "start", agent_ctr]),
        shlex.join(["docker", "exec", server_ctr, "board-harness-cli", "restart", "--container-started", agent_name]),
    ]

    return LauncherPlan(
        action="restart",
        session_id=sid,
        session_dir=session_dir_str,
        commands=commands,
    )


def plan_open(
    *,
    session_dir: Path | str,
    config: HarnessConfig | None = None,
) -> LauncherPlan:
    """Plan minting a fresh single-use page link from the running server and opening it in the browser."""
    _ = config
    record = _load_session_record(session_dir)
    sid = record.session_id
    session_dir_str = _normalize_session_dir_str(session_dir)
    server_ctr = server_container_name(sid)

    cmd = _build_open_browser_command(server_ctr, wait_ready=False)

    return LauncherPlan(
        action="open",
        session_id=sid,
        session_dir=session_dir_str,
        commands=[cmd],
    )


def plan_delete(
    *,
    session_dir: Path | str,
    remove_folder: bool = False,
    config: HarnessConfig | None = None,
    host_session_dir: Path | str | None = None,
) -> LauncherPlan:
    """Plan deleting containers, networks, and optionally the session folder without starting the server."""
    _ = config
    record = _load_session_record(session_dir)
    sid = record.session_id
    session_dir_str = _normalize_session_dir_str(
        host_session_dir if host_session_dir is not None else session_dir
    )

    commands: list[str] = []

    # 1. Remove all containers first so no active endpoints block network removal.
    server_ctr = server_container_name(sid)
    commands.append(f"{shlex.join(['docker', 'rm', '-f', server_ctr])} 2>/dev/null || true")
    for agent in record.agents:
        ctr = agent_container_name(sid, agent.name)
        commands.append(f"{shlex.join(['docker', 'rm', '-f', ctr])} 2>/dev/null || true")

    # 2. Remove all networks created for the session.
    egress_net = egress_network_name(sid)
    commands.append(f"{shlex.join(['docker', 'network', 'rm', egress_net])} 2>/dev/null || true")
    for agent in record.agents:
        net = agent_network_name(sid, agent.name)
        commands.append(f"{shlex.join(['docker', 'network', 'rm', net])} 2>/dev/null || true")

    # 3. Optionally remove the host session folder.
    if remove_folder:
        commands.append(shlex.join(["rm", "-rf", session_dir_str]))

    return LauncherPlan(
        action="delete",
        session_id=sid,
        session_dir=session_dir_str,
        commands=commands,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="board-harness-helper")
    parser.add_argument("--config", type=Path, default=None, help="Path to config.toml")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit full LauncherPlan JSON")
    parser.add_argument(
        "--meta-header",
        action="store_true",
        dest="meta_header",
        help="Emit #BH_META_* session metadata lines before commands",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_start = sub.add_parser("start")
    p_start.add_argument("--session-dir", default=None)
    p_start.add_argument("--session-id", default=None)
    p_start.add_argument("--model", action="append", dest="models", default=[])
    p_start.add_argument("--network", dest="network_mode", default="open", choices=["open", "closed"])
    p_start.add_argument("--problem", dest="problem_text", default=None)
    p_start.add_argument("--problem-file", dest="problem_path", default=None)
    p_start.add_argument("--file", action="append", dest="starting_files", default=[])
    p_start.add_argument("--present-key-env", action="append", dest="present_key_envs", default=[])
    p_start.add_argument("--live-server", action="append", dest="live_servers", default=[])
    p_start.add_argument("--no-open", action="store_true", dest="no_open", default=False)

    p_resume = sub.add_parser("resume")
    p_resume.add_argument("session_dir")
    p_resume.add_argument("--host-session-dir", default=None)
    p_resume.add_argument("--present-key-env", action="append", dest="present_key_envs", default=[])
    p_resume.add_argument("--live-server", action="append", dest="live_servers", default=[])
    p_resume.add_argument("--no-open", action="store_true", dest="no_open", default=False)

    p_stop = sub.add_parser("stop")
    p_stop.add_argument("session_dir")
    p_stop.add_argument("--host-session-dir", default=None)

    p_restart = sub.add_parser("restart")
    p_restart.add_argument("session_dir")
    p_restart.add_argument("agent_name")
    p_restart.add_argument("--host-session-dir", default=None)

    p_open = sub.add_parser("open")
    p_open.add_argument("session_dir")
    p_open.add_argument("--host-session-dir", default=None)

    p_delete = sub.add_parser("delete")
    p_delete.add_argument("session_dir")
    p_delete.add_argument("--host-session-dir", default=None)
    p_delete.add_argument("--remove-folder", action="store_true")

    return parser


def _presence_env(present_key_envs: Sequence[str]) -> dict[str, str]:
    """Build a presence-only env map (never real secrets) from `--present-key-env` flags or `os.environ`."""
    if present_key_envs:
        return {name: "present" for name in present_key_envs if name}
    return dict(os.environ)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint (`board-harness-helper`) emitting one shell-safe command per line."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    try:
        if args.action == "start":
            plan = plan_start(
                session_dir=args.session_dir,
                session_id=args.session_id,
                models=args.models or None,
                network_mode=args.network_mode,
                problem_text=args.problem_text,
                problem_path=args.problem_path,
                starting_files=args.starting_files,
                env=_presence_env(args.present_key_envs),
                live_server_containers=args.live_servers,
                config=cfg,
                open_browser=not args.no_open,
            )
        elif args.action == "resume":
            plan = plan_resume(
                session_dir=args.session_dir,
                env=_presence_env(args.present_key_envs),
                live_server_containers=args.live_servers,
                config=cfg,
                host_session_dir=args.host_session_dir,
                open_browser=not args.no_open,
            )
        elif args.action == "stop":
            plan = plan_stop(session_dir=args.session_dir, config=cfg)
        elif args.action == "restart":
            plan = plan_restart(session_dir=args.session_dir, agent_name=args.agent_name, config=cfg)
        elif args.action == "open":
            plan = plan_open(session_dir=args.session_dir, config=cfg)
        elif args.action == "delete":
            plan = plan_delete(
                session_dir=args.session_dir,
                remove_folder=bool(args.remove_folder),
                config=cfg,
                host_session_dir=args.host_session_dir,
            )
        else:
            raise ValueError(f"Unsupported action: {args.action!r}")
    except (ValueError, FileNotFoundError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1

    if args.as_json:
        sys.stdout.write(plan.model_dump_json() + "\n")
    else:
        if args.meta_header:
            if "\n" not in plan.session_id and "\r" not in plan.session_id:
                sys.stdout.write(f"#BH_META_SID {plan.session_id}\n")
            if "\n" not in plan.session_dir and "\r" not in plan.session_dir:
                sys.stdout.write(f"#BH_META_DIR {plan.session_dir}\n")
        for cmd in plan.commands:
            sys.stdout.write(cmd + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
