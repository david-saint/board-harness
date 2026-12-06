"""Wave-1 behavioural spec for ``board_harness.launcher.helper`` and the Docker topology it drives.

Two layers:

1. FAST unit tests (no Docker). Each ``plan_*`` result is *executed for real* through ``sh -c`` with a fake
   ``docker`` / ``open`` / ``sleep`` placed first on ``PATH``. The fake keeps a tiny model of containers, networks,
   attachments and bind mounts, logs every call (argv, parsed flags, stdin, host-folder snapshot) and can simulate an
   empty/stale bind mount, a not-yet-ready key socket, missing containers, etc. That makes quoting, ordering,
   fail-fast and idempotency assertions about *behaviour*, not about string shapes.
2. LIVE tests (``@pytest.mark.docker``). They run the real plan against a real Docker daemon, using a tiny
   stand-in image derived from the already-present ``python:3.12-slim`` (never pulled; skipped when absent).

Interface decisions that go BEYOND ``contracts/API_CONTRACTS.md`` (the contract only says ``plan_start(...)``):

* All planners are keyword-only and pure (no filesystem or Docker access); they return a
  ``board_harness.core.models.LauncherPlan`` whose ``commands`` are single-line ``sh`` commands run in order by the
  thin launcher (``eval``/``sh -c``), aborting at the first non-zero exit. No command contains a newline.
  ``plan_start(session_dir=None, session_id=None, models=None, network_mode="open", problem_text=None,
  problem_path=None, starting_files=(), env, live_server_containers=(), config=None, rng=None, open_browser=True)``
  ``plan_resume(session_dir, env, live_server_containers=(), config=None, open_browser=True)``
  ``plan_stop(session_dir, config=None)``  ``plan_restart(session_dir, agent_name, config=None)``
  ``plan_delete(session_dir, remove_folder=False, config=None)``  ``plan_open(session_dir, config=None)``
* ``env`` is the host environment; only the *presence* of the provider key variables is consulted and values must
  never be copied into the plan. ``live_server_containers`` is the output of
  ``docker ps --filter label=board-harness.role=server`` (names); any entry makes start/resume refuse.
* Refusals raise ``ValueError`` (an application-specific subclass is fine).
* Container / network names are a deterministic function of the session id and agent name, so resume/stop/delete
  /restart address exactly what start created. The roster for those plans comes from the session folder (the server's
  ``state.db`` and/or a manifest written by start's own commands); ``delete`` must also work after a start that
  failed before any server ever initialised ``state.db``.
* Agent containers receive ``BOARD_SERVER_URL``, ``BOARD_PROXY_TOKEN`` (per-agent token), ``BOARD_AGENT_NAME``,
  ``BOARD_OTHER_AGENTS`` (comma separated) and ``BOARD_MODEL`` (``<catalogue key>@<effort>``) via ``-e``.
* Sentinel preflight uses plain POSIX tools through ``docker exec`` WITHOUT ``-i`` (cat/test/sh -c ...), the key
  hand-off is ``docker exec -i`` WITH the JSON ``{key_env: value}`` on stdin, retries while the server's socket is
  not ready, and names the unix socket path (``*.sock``) in the command line.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import random
import re
import shlex
import shutil
import socket
import subprocess
import sys
import textwrap
import time
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from board_harness.core.catalog import load_catalog
from board_harness.core.config import HarnessConfig
from board_harness.core.db import Database
from board_harness.core.models import LauncherPlan, utc_now_iso
from board_harness.launcher.helper import (
    plan_delete,
    plan_open,
    plan_restart,
    plan_resume,
    plan_start,
    plan_stop,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRATCH_PARENT = Path(__file__).resolve().parent

SECRETS = {
    "ANTHROPIC_API_KEY": "sk-ant-api03-SECRETSECRET-anthropic",
    "GEMINI_API_KEY": "AIzaSy-SECRETSECRET-gemini",
    "OPENROUTER_API_KEY": "sk-or-v1-SECRETSECRET-openrouter",
}
HOST_ENV = {
    **SECRETS,
    "ZSH_OTHER_SECRET": "unrelated-secret-that-must-never-leak",
    "HOME": "/Users/someone",
}
SESSION_ID = "bhsess1"
AWKWARD_NAME = "my 'session' 1"
HOSTILE_NAME = "it's \"q\" $(touch PWNED) `touch PWNED2` ; & | # ~ * ?"
DEFAULT_LINEUP = ["opus", "gemini"]


# =====================================================================================================
# Fake docker / open / sleep (used by every unit test below)
# =====================================================================================================

FAKE_TOOLS_PY = r'''
import binascii, json, os, sys

tool = sys.argv[1]
argv = sys.argv[2:]
with open(os.environ["FAKE_DOCKER_CFG"]) as fh:
    CFG = json.load(fh)
LOG, STATE = CFG["log"], CFG["state"]

VALUE_FLAGS = {"--name", "--network", "--net", "-v", "--volume", "--mount", "-e", "--env", "--label", "-l",
               "--memory", "-m", "--cpus", "--pids-limit", "--restart", "-p", "--publish", "--hostname", "-h",
               "--user", "-u", "--workdir", "-w", "--entrypoint", "--network-alias", "--add-host", "--dns",
               "--env-file", "--cap-add", "--cap-drop", "--security-opt", "--ulimit", "--shm-size", "--tmpfs",
               "--log-driver", "--stop-timeout", "--pid", "--ipc", "--platform", "--cpu-shares", "--init-path",
               "--memory-swap", "--driver", "-d_", "--subnet", "--alias", "--detach-keys", "-t_", "--time"}
ALIASES = {"-v": "--volume", "-e": "--env", "-p": "--publish", "-l": "--label", "-m": "--memory",
           "-d": "--detach", "-h": "--hostname", "-u": "--user", "-w": "--workdir", "--net": "--network",
           "-i": "--interactive", "-t": "--tty", "-f": "--force"}


def norm(flag):
    return ALIASES.get(flag, flag)


def parse(args, stop_at_positional=True):
    flags, positional, i = {}, [], 0
    while i < len(args):
        a = args[i]
        if positional and stop_at_positional:
            positional.append(a); i += 1; continue
        if a.startswith("--") and "=" in a:
            k, v = a.split("=", 1); flags.setdefault(norm(k), []).append(v); i += 1
        elif a.startswith("--") or (a.startswith("-") and len(a) == 2):
            if a in VALUE_FLAGS:
                flags.setdefault(norm(a), []).append(args[i + 1]); i += 2
            else:
                flags.setdefault(norm(a), []).append(True); i += 1
        elif a.startswith("-") and len(a) > 2:
            if a[:2] in VALUE_FLAGS:
                flags.setdefault(norm(a[:2]), []).append(a[2:]); i += 1
            else:
                for ch in a[1:]:
                    flags.setdefault(norm("-" + ch), []).append(True)
                i += 1
        else:
            positional.append(a); i += 1
    return flags, positional


def snapshot():
    root, out = CFG.get("watch_dir"), {}
    if root and os.path.isdir(root):
        for dp, _dn, fn in os.walk(root):
            for f in fn:
                p = os.path.join(dp, f)
                if os.path.islink(p):
                    continue
                try:
                    data = open(p, "rb").read() if os.path.getsize(p) <= 4096 else b"<big>"
                    out[os.path.relpath(p, root)] = data.decode("utf-8", "replace")
                except OSError:
                    pass
    return out


def load_state():
    if os.path.exists(STATE):
        with open(STATE) as fh:
            return json.load(fh)
    return {
        "containers": {n: {"running": False, "rm": False, "networks": [], "aliases": {}, "mounts": []}
                       for n in CFG.get("initial_containers", [])},
        "networks": {n: {"internal": False} for n in CFG.get("initial_networks", [])},
        "exec_i_failures_left": CFG.get("exec_i_failures", 0),
    }


state = load_state()
seq = sum(1 for _ in open(LOG)) if os.path.exists(LOG) else 0
entry = {"tool": tool, "argv": argv, "seq": seq, "watch": snapshot(), "kind": tool}
errors = []


def err(msg):
    errors.append(msg)
    print(msg, file=sys.stderr)


def cid(name):
    return format(binascii.crc32(name.encode()), "08x") * 8


def detach_everywhere(name):
    state["containers"].pop(name, None)


def mirror(src, mode):
    import shutil, tempfile
    from pathlib import Path
    tmp = tempfile.mkdtemp(prefix="fake-mount-")
    if mode == "empty":
        return tmp
    shutil.rmtree(tmp)
    shutil.copytree(src, tmp, symlinks=True)
    for dp, _dn, fn in os.walk(tmp):
        for f in fn:
            p = os.path.join(dp, f)
            if not os.path.islink(p):
                Path(p).write_text("STALE-OLD-CONTENT")
    return tmp


EMULATED = {"cat", "test", "[", "ls", "head", "tail", "grep", "sh", "bash", "stat", "wc", "printf", "echo", "true",
            "false", "cmp", "diff", "od", "tr", "sed", "awk", "readlink", "basename", "dirname", "md5sum",
            "sha256sum", "shasum", "find", "tee"}


def do_create_or_run(sub):
    flags, positional = parse(argv[1:])
    image, command = (positional[0] if positional else None), positional[1:]
    name = (flags.get("--name") or [None])[0]
    mounts = []
    for v in flags.get("--volume", []):
        parts = v.split(":")
        mounts.append([parts[0], parts[1] if len(parts) > 1 else None, "ro" in (parts[2].split(",") if len(parts) > 2 else [])])
    for m in flags.get("--mount", []):
        kv = dict(x.split("=", 1) if "=" in x else (x, "true") for x in m.split(","))
        mounts.append([kv.get("source") or kv.get("src"), kv.get("target") or kv.get("destination") or kv.get("dst"),
                       "readonly" in kv or "ro" in kv])
    env = {}
    for e in flags.get("--env", []):
        if "=" in e:
            k, v = e.split("=", 1); env[k] = v
        else:
            env[e] = os.environ.get(e)
    labels = {}
    for lab in flags.get("--label", []):
        k, _, v = lab.partition("="); labels[k] = v
    networks = flags.get("--network", [])
    entry.update(kind=sub, name=name, image=image, command=command, flags=flags, env=env, labels=labels,
                 mounts=mounts, networks=networks,
                 mount_sources=[{"source": m[0], "exists": os.path.exists(m[0] or "/nonexistent")} for m in mounts])
    if CFG.get("fail_on") == sub or (CFG.get("fail_create_containing") and sub == "create"
                                      and CFG["fail_create_containing"] in (name or "")):
        err(f"Error response from daemon: simulated {sub} failure"); return 1
    if name in state["containers"]:
        err(f'docker: Error response from daemon: Conflict. The container name "/{name}" is already in use'); return 125
    for n in networks:
        if n not in ("bridge", "host", "none") and n not in state["networks"]:
            err(f"docker: Error response from daemon: network {n} not found"); return 125
    state["containers"][name] = {"running": sub == "run", "rm": "--rm" in flags, "networks": list(networks),
                                 "aliases": {}, "mounts": [m[:2] for m in mounts]}
    print(cid(name))
    return 0


def do_exec():
    flags, positional = parse(argv[1:])
    name, command = positional[0], positional[1:]
    entry.update(kind="exec", container=name, command=command, interactive="--interactive" in flags)
    c = state["containers"].get(name)
    if c is None:
        err(f"Error response from daemon: No such container: {name}"); return 1
    if not c["running"]:
        err(f"Error response from daemon: container {cid(name)} is not running"); return 1
    if "--interactive" in flags:
        entry["stdin"] = sys.stdin.read()
        if CFG.get("exec_i_always_fail"):
            err("simulated: key socket never appears"); return 1
        if state["exec_i_failures_left"] > 0:
            state["exec_i_failures_left"] -= 1
            err("simulated: key socket not ready yet"); return 1
        return 0
    if not command:
        return 0
    if os.path.basename(command[0]) in EMULATED:
        mode = CFG.get("mount_mode", "ok")
        mapped = list(command)
        for src, dst in sorted(c["mounts"], key=lambda m: -len(m[1] or "")):
            if not dst or dst == "/":
                continue
            eff = src if mode == "ok" else mirror(src, mode)
            mapped = [t.replace(dst, eff) for t in mapped]
        import subprocess
        try:
            r = subprocess.run(mapped, capture_output=True, text=True, timeout=30)
        except FileNotFoundError:
            err(f"OCI runtime exec failed: exec failed: unable to start container process: exec: {command[0]!r}: not found")
            return 127
        sys.stdout.write(r.stdout); sys.stderr.write(r.stderr)
        return r.returncode
    if command[:2] == ["board-harness-cli", "open"]:
        if "exec_stdout" in CFG:
            sys.stdout.write(CFG["exec_stdout"])
        else:
            sys.stdout.write(CFG.get("open_exec_stdout", "http://localhost:8080/#fake-boot-nonce\n"))
        return 0
    sys.stdout.write(CFG.get("exec_stdout", ""))
    return 0


def do_main():
    if tool in ("open", "xdg-open"):
        return 0
    if not argv:
        return 0
    sub = argv[0]
    entry["kind"] = sub
    if sub == "network":
        action = argv[1] if len(argv) > 1 else ""
        entry["kind"] = f"network {action}"
        rest = argv[2:]
        if action == "create":
            flags, positional = parse(rest, stop_at_positional=False)
            name = positional[-1]
            entry.update(name=name, flags=flags, internal="--internal" in flags,
                         labels=dict(x.partition("=")[::2] for x in flags.get("--label", [])))
            if name in state["networks"]:
                err(f"Error response from daemon: network with name {name} already exists"); return 1
            state["networks"][name] = {"internal": "--internal" in flags}
            print(cid(name)); return 0
        if action == "connect":
            flags, positional = parse(rest, stop_at_positional=False)
            net, ctr = positional[-2], positional[-1]
            entry.update(network=net, container=ctr, aliases=flags.get("--alias", []))
            if net not in state["networks"]:
                err(f"Error response from daemon: network {net} not found"); return 1
            if ctr not in state["containers"]:
                err(f"Error response from daemon: No such container: {ctr}"); return 1
            c = state["containers"][ctr]
            if net not in c["networks"]:
                c["networks"].append(net)
            c["aliases"].setdefault(net, []).extend(flags.get("--alias", []))
            return 0
        if action in ("rm", "remove"):
            _flags, names = parse(rest, stop_at_positional=False)
            entry["names"] = names
            for n in names:
                if n not in state["networks"]:
                    err(f"Error response from daemon: network {n} not found"); continue
                users = [k for k, v in state["containers"].items() if n in v["networks"]]
                if users:
                    err(f"Error response from daemon: error while removing network: network {n} has active endpoints ({users})")
                    continue
                del state["networks"][n]
            return 1 if errors else 0
        return 0
    if sub in ("create", "run"):
        return do_create_or_run(sub)
    if sub in ("start", "stop", "kill", "restart"):
        _flags, names = parse(argv[1:], stop_at_positional=False)
        entry["names"] = names
        for n in names:
            c = state["containers"].get(n)
            if c is None:
                err(f"Error response from daemon: No such container: {n}"); continue
            if sub in ("start", "restart"):
                c["running"] = True
            else:
                c["running"] = False
                if c["rm"]:
                    detach_everywhere(n)
        return 1 if errors else 0
    if sub == "rm":
        flags, names = parse(argv[1:], stop_at_positional=False)
        entry["names"] = names
        for n in names:
            c = state["containers"].get(n)
            if c is None:
                err(f"Error response from daemon: No such container: {n}"); continue
            if c["running"] and "--force" not in flags:
                err(f"Error response from daemon: cannot remove container {n}: container is running"); continue
            detach_everywhere(n)
        return 1 if errors else 0
    if sub == "exec":
        return do_exec()
    if sub == "port":
        hp = CFG.get("host_port", "")
        if hp:
            print(f"127.0.0.1:{hp}")
        return 0
    if sub == "inspect":
        print("[]"); return 0
    return 0


rc = do_main()
with open(LOG, "a") as fh:
    fh.write(json.dumps(entry) + "\n")
with open(STATE, "w") as fh:
    json.dump(state, fh)
sys.exit(rc)
'''


@dataclass
class CmdResult:
    index: int
    command: str
    returncode: int
    stdout: str
    stderr: str


@dataclass
class PlanRun:
    results: list[CmdResult]
    entries: list[dict[str, Any]]
    state: dict[str, Any]
    total_commands: int

    @property
    def ok(self) -> bool:
        return all(r.returncode == 0 for r in self.results) and len(self.results) == self.total_commands

    @property
    def failed(self) -> CmdResult | None:
        return next((r for r in self.results if r.returncode != 0), None)

    @property
    def docker(self) -> list[dict[str, Any]]:
        return [e for e in self.entries if e["tool"] == "docker"]

    def kind(self, kind: str) -> list[dict[str, Any]]:
        return [e for e in self.docker if e["kind"] == kind]

    def index_of(self, entry: dict[str, Any]) -> int:
        return entry["seq"]

    @property
    def creates(self) -> list[dict[str, Any]]:
        return self.kind("create")

    @property
    def server_run(self) -> dict[str, Any]:
        (run,) = self.kind("run")
        return run

    @property
    def sentinel_execs(self) -> list[dict[str, Any]]:
        return [
            e
            for e in self.kind("exec")
            if not e["interactive"] and e["command"][:2] != ["board-harness-cli", "open"]
        ]

    @property
    def open_execs(self) -> list[dict[str, Any]]:
        return [
            e
            for e in self.kind("exec")
            if not e["interactive"] and e["command"][:2] == ["board-harness-cli", "open"]
        ]

    @property
    def handoffs(self) -> list[dict[str, Any]]:
        return [e for e in self.kind("exec") if e["interactive"]]

    @property
    def started(self) -> list[str]:
        return [n for e in self.kind("start") for n in e["names"]]

    @property
    def opened(self) -> list[list[str]]:
        return [e["argv"] for e in self.entries if e["tool"] == "open"]


class FakeDocker:
    """A directory with fake ``docker``/``open``/``xdg-open``/``sleep`` executables and their shared state."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir(parents=True)
        self.home = root / "home"
        self.home.mkdir()
        py = root / "fake_tools.py"
        py.write_text(FAKE_TOOLS_PY, encoding="utf-8")
        for tool in ("docker", "open", "xdg-open"):
            script = self.bin / tool
            script.write_text(
                f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -S {shlex.quote(str(py))} {tool} \"$@\"\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
        (self.bin / "sleep").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.bin / "sleep").chmod(0o755)
        self.log = root / "calls.jsonl"
        self.state = root / "state.json"
        self.cfg: dict[str, Any] = {"log": str(self.log), "state": str(self.state), "mount_mode": "ok"}
        self.cfg_path = root / "cfg.json"
        self._flush()

    def _flush(self) -> None:
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")

    def configure(self, **kwargs: Any) -> None:
        self.cfg.update(kwargs)
        self._flush()

    def reset_state(self, *, containers: Sequence[str] = (), networks: Sequence[str] = ()) -> None:
        self.state.unlink(missing_ok=True)
        self.configure(initial_containers=list(containers), initial_networks=list(networks))

    def run(
        self,
        plan: LauncherPlan,
        *,
        env: dict[str, str] | None = None,
        safe_root: Path | None = None,
        stdin_text: str = "",
    ) -> PlanRun:
        offset = sum(1 for _ in self.log.open()) if self.log.exists() else 0
        run_env = {
            "PATH": f"{self.bin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(self.home),
            "FAKE_DOCKER_CFG": str(self.cfg_path),
            "LC_ALL": "en_US.UTF-8",
            **(env if env is not None else HOST_ENV),
        }
        run_env["HOME"] = str(self.home)
        results: list[CmdResult] = []
        for index, command in enumerate(plan.commands):
            self.assert_command_is_safe(command, safe_root)
            proc = subprocess.run(
                ["sh", "-c", command],
                env=run_env,
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=60,
                cwd=self.home,
            )
            results.append(CmdResult(index, command, proc.returncode, proc.stdout, proc.stderr))
            if proc.returncode != 0:
                break
        entries = [json.loads(line) for line in self.log.read_text().splitlines()[offset:]] if self.log.exists() else []
        state = json.loads(self.state.read_text()) if self.state.exists() else {"containers": {}, "networks": {}}
        return PlanRun(results, entries, state, len(plan.commands))

    @staticmethod
    def assert_command_is_safe(command: str, safe_root: Path | None) -> None:
        assert "\n" not in command and "\r" not in command, "plan commands must be single-line"
        try:
            tokens = shlex.split(command)
        except ValueError as exc:
            pytest.fail(f"command is not validly shell-quoted ({exc}): {command[:200]}")
        for i, tok in enumerate(tokens):
            starts_command = i == 0 or tokens[i - 1] in {";", "&&", "||", "|", "{", "then", "do"}
            if tok == "rm" and starts_command and safe_root is not None:
                for target in tokens[i + 1 :]:
                    if target in {"|", "||", "&&", ";"}:
                        break
                    if not target.startswith("-") and not str(Path(target)).startswith(str(safe_root)):
                        pytest.fail(f"refusing to run an rm outside the test sandbox: {command[:200]}")


@pytest.fixture
def fake(tmp_path: Path) -> FakeDocker:
    return FakeDocker(tmp_path / "fake-docker")


# =====================================================================================================
# Plan-building helpers
# =====================================================================================================


def session_path(tmp_path: Path, name: str = AWKWARD_NAME) -> Path:
    return tmp_path / "External SSD" / name


def start_kwargs(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "session_dir": session_path(tmp_path),
        "session_id": SESSION_ID,
        "problem_text": "Solve the thing",
        "env": dict(HOST_ENV),
        "live_server_containers": (),
        "rng": random.Random(7),
    }
    kwargs.update(overrides)
    return kwargs


def make_start(tmp_path: Path, **overrides: Any) -> LauncherPlan:
    return plan_start(**start_kwargs(tmp_path, **overrides))


@dataclass
class Booted:
    plan: LauncherPlan
    run: PlanRun
    session_dir: Path
    roster: list[tuple[str, str]]  # (agent name, BOARD_MODEL)
    fake: FakeDocker | None = None
    root: Path | None = None

    @property
    def agent_containers(self) -> dict[str, str]:
        return {c["env"]["BOARD_AGENT_NAME"]: c["name"] for c in self.run.creates}

    @property
    def server_name(self) -> str:
        return self.run.server_run["name"]


def boot(fake: FakeDocker, tmp_path: Path, **overrides: Any) -> Booted:
    kwargs = start_kwargs(tmp_path, **overrides)
    plan = plan_start(**kwargs)
    fake.configure(watch_dir=str(kwargs["session_dir"]))
    run = fake.run(plan, safe_root=tmp_path)
    assert run.ok, f"start plan failed: {run.failed}"
    roster = [(c["env"]["BOARD_AGENT_NAME"], c["env"]["BOARD_MODEL"]) for c in run.creates]
    return Booted(plan, run, Path(kwargs["session_dir"]), roster, fake, tmp_path)


@pytest.fixture(scope="module")
def default_boot(tmp_path_factory: pytest.TempPathFactory) -> Booted:
    """One shared, read-only default start (open network, opus + gemini) for the many inspection-only tests."""
    root = tmp_path_factory.mktemp("default-boot")
    return boot(FakeDocker(root / "fake-docker"), root)


def seed_session_db(session_dir: Path, session_id: str, network_mode: str, roster: list[tuple[str, str]]) -> None:
    """What the server would have written on first boot: the roster and network mode, in state.db."""
    session_dir.mkdir(parents=True, exist_ok=True)
    db = Database(session_dir / "state.db")
    db.init_schema()
    now = utc_now_iso()
    db.execute(
        "INSERT INTO session_meta (id, session_id, title, network_mode, status, host_shared_path, created_at, updated_at)"
        " VALUES (1, ?, 'test', ?, 'active', ?, ?, ?)",
        (session_id, network_mode, str(session_dir / "shared"), now, now),
    )
    catalog = load_catalog()
    for name, model in roster:
        m = catalog.resolve(model)
        db.execute(
            "INSERT INTO agents (name, model_alias, display_name, provider_route, freehand_provider, model_id,"
            " reasoning_effort, state, token_hash, openrouter_session_uuid, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'idle', ?, ?, ?)",
            (
                name, m.model_alias, m.display_name, m.provider_route, m.freehand_provider, m.model_id,
                m.reasoning_effort, hashlib.sha256(name.encode()).hexdigest(), str(uuid.uuid4()), now,
            ),
        )  # fmt: skip
    db.close()


def all_text(booted: Booted) -> str:
    return "\n".join(booted.plan.commands) + json.dumps(booted.run.entries) + booted.plan.model_dump_json()


def flag(entry: dict[str, Any], name: str) -> list[Any]:
    return entry["flags"].get(name, [])


# =====================================================================================================
# 1. Plan shape, purity, refusals
# =====================================================================================================


class TestPlanShape:
    def test_start_plan_metadata(self, tmp_path: Path) -> None:
        plan = make_start(tmp_path)
        assert plan.action == "start"
        assert plan.session_id == SESSION_ID
        assert plan.session_dir == str(session_path(tmp_path))
        assert plan.commands and all(isinstance(c, str) and c.strip() for c in plan.commands)

    def test_no_command_contains_a_newline_so_the_thin_launcher_can_read_them_line_by_line(self, tmp_path: Path) -> None:
        plan = make_start(tmp_path, problem_text="line1\nline2 'q' \"d\" $(x) `y`\r\nend\n")
        assert all("\n" not in c and "\r" not in c for c in plan.commands)

    def test_default_lineup_requires_exactly_the_anthropic_and_gemini_keys(self, tmp_path: Path) -> None:
        assert make_start(tmp_path).required_key_envs == ["ANTHROPIC_API_KEY", "GEMINI_API_KEY"]

    def test_openrouter_key_is_listed_once_even_for_two_openrouter_agents(self, tmp_path: Path) -> None:
        plan = make_start(tmp_path, models=["opus", "gpt-6.1", "gpt-6.2"])
        assert plan.required_key_envs == ["ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"]

    def test_only_the_keys_of_chosen_models_are_required(self, tmp_path: Path) -> None:
        env = {"ANTHROPIC_API_KEY": "x", "GEMINI_API_KEY": "y"}
        plan = make_start(tmp_path, env=env)  # no OPENROUTER key anywhere: fine for the default lineup
        assert "OPENROUTER_API_KEY" not in plan.required_key_envs

    def test_sentinel_nonce_is_present_url_safe_and_fresh_per_plan(self, tmp_path: Path) -> None:
        a, b = make_start(tmp_path), make_start(tmp_path)
        assert a.sentinel_nonce and re.fullmatch(r"[A-Za-z0-9_-]{16,}", a.sentinel_nonce)
        assert a.sentinel_nonce != b.sentinel_nonce

    def test_planning_is_pure_it_neither_creates_the_session_folder_nor_needs_inputs_to_exist(
        self, tmp_path: Path
    ) -> None:
        session = session_path(tmp_path)
        make_start(
            tmp_path,
            problem_text=None,
            problem_path=tmp_path / "does-not-exist" / "problem.md",
            starting_files=[tmp_path / "nope.txt"],
        )
        assert not session.exists()
        assert not session.parent.exists()

    def test_session_dir_is_reported_verbatim_not_resolved(self, tmp_path: Path) -> None:
        link = tmp_path / "link"
        link.symlink_to(tmp_path, target_is_directory=True)
        plan = make_start(tmp_path, session_dir=link / "sess")
        assert plan.session_dir == str(link / "sess")

    def test_omitted_session_dir_defaults_to_the_configured_base_plus_session_id(self, tmp_path: Path) -> None:
        config = HarnessConfig(sessions_base_dir=tmp_path / "base dir")
        plan = make_start(tmp_path, session_dir=None, config=config)
        assert plan.session_dir == str(tmp_path / "base dir" / SESSION_ID)

    def test_exactly_one_of_problem_text_or_problem_path_is_required(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            make_start(tmp_path, problem_text=None, problem_path=None)
        with pytest.raises(ValueError):
            make_start(tmp_path, problem_text="x", problem_path=tmp_path / "p.md")

    def test_two_sessions_never_share_container_or_network_names(self, fake: FakeDocker, tmp_path: Path) -> None:
        a = boot(fake, tmp_path / "a", session_id="aaaa1111")
        fake.reset_state()
        b = boot(fake, tmp_path / "b", session_id="bbbb2222")

        def names(booted: Booted) -> set[str]:
            nets = {e["name"] for e in booted.run.kind("network create")}
            return {c["name"] for c in booted.run.creates} | {booted.server_name} | nets

        assert names(a).isdisjoint(names(b))

    def test_an_unused_catalogue_alias_resolves_like_the_catalogue_does(self, tmp_path: Path) -> None:
        plan = make_start(tmp_path, models=["claude-opus-5-5", "neon"])
        assert plan.required_key_envs == ["ANTHROPIC_API_KEY", "GEMINI_API_KEY"]


class TestRefusals:
    @pytest.mark.parametrize("models", [["opus"], ["gemini@low"]])
    def test_fewer_than_two_agents(self, tmp_path: Path, models: list[str]) -> None:
        with pytest.raises(ValueError, match=r"(?i)at least 2|two agents|2 agents"):
            make_start(tmp_path, models=models)
        assert not session_path(tmp_path).exists()

    @pytest.mark.parametrize("models", [None, []])
    def test_no_list_means_the_default_lineup_not_an_error(self, tmp_path: Path, models: list[str] | None) -> None:
        assert make_start(tmp_path, models=models).required_key_envs == ["ANTHROPIC_API_KEY", "GEMINI_API_KEY"]

    def test_unknown_model(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=r"(?i)unknown model"):
            make_start(tmp_path, models=["opus", "gpt-9-turbo"])

    def test_effort_the_model_does_not_allow(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=r"(?i)effort"):
            make_start(tmp_path, models=["opus", "gemini@max"])

    def test_more_agents_than_names_in_the_pool(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            make_start(tmp_path, models=["opus"] * 50)

    @pytest.mark.parametrize(
        ("missing", "models"),
        [
            ("ANTHROPIC_API_KEY", None),
            ("GEMINI_API_KEY", None),
            ("OPENROUTER_API_KEY", ["opus", "gpt-6.1"]),
        ],
    )
    def test_missing_provider_key_is_named(self, tmp_path: Path, missing: str, models: list[str] | None) -> None:
        env = {k: v for k, v in HOST_ENV.items() if k != missing}
        with pytest.raises(ValueError, match=missing):
            make_start(tmp_path, env=env, models=models)
        assert not session_path(tmp_path).exists()

    @pytest.mark.parametrize("blank", ["", "   ", "\t"])
    def test_blank_provider_key_counts_as_missing(self, tmp_path: Path, blank: str) -> None:
        with pytest.raises(ValueError, match="GEMINI_API_KEY"):
            make_start(tmp_path, env={**HOST_ENV, "GEMINI_API_KEY": blank})

    def test_every_missing_key_is_reported_not_just_the_first(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError) as info:
            make_start(tmp_path, env={"HOME": "/x"})
        assert "ANTHROPIC_API_KEY" in str(info.value) and "GEMINI_API_KEY" in str(info.value)

    def test_error_text_never_contains_secret_values(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError) as info:
            make_start(tmp_path, env={**HOST_ENV, "GEMINI_API_KEY": ""}, models=["opus", "bogus"])
        assert not any(v in str(info.value) for v in SECRETS.values())

    def test_another_live_session_blocks_start_and_is_named(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="bh-other-session-server"):
            make_start(tmp_path, live_server_containers=["bh-other-session-server"])

    def test_another_live_session_blocks_resume(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        with pytest.raises(ValueError, match="bh-other-session-server"):
            plan_resume(
                session_dir=booted.session_dir, env=dict(HOST_ENV), live_server_containers=["bh-other-session-server"]
            )

    def test_resume_of_a_folder_that_is_not_a_session_is_refused(self, tmp_path: Path) -> None:
        empty = tmp_path / "nothing here"
        empty.mkdir()
        with pytest.raises((ValueError, FileNotFoundError)):
            plan_resume(session_dir=empty, env=dict(HOST_ENV), live_server_containers=())

    def test_resume_needs_the_keys_of_the_agents_stored_in_the_session(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path, models=["opus", "gpt-6.1"])
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
            plan_resume(
                session_dir=booted.session_dir,
                env={k: v for k, v in HOST_ENV.items() if k != "OPENROUTER_API_KEY"},
                live_server_containers=(),
            )


# =====================================================================================================
# 2. Quoting: spaces, quotes and shell metacharacters in paths and text
# =====================================================================================================


class TestQuotingAndPaths:
    LITERAL = "/Volumes/External SSD/my 'session' 1/problem.md"

    def test_literal_example_path_is_shell_quoted_so_no_space_splits_a_token(self) -> None:
        session = Path("/Volumes/External SSD/my 'session' 1")
        plan = plan_start(
            session_dir=session,
            session_id=SESSION_ID,
            problem_text=None,
            problem_path=self.LITERAL,
            env=dict(HOST_ENV),
            rng=random.Random(1),
        )
        fragments = {f for f in str(session).split() if f}
        touching = [c for c in plan.commands if "External SSD" in c]
        assert touching, "some command must mention the session folder"
        for command in touching:
            tokens = shlex.split(command)
            assert not (fragments & set(tokens)), f"path was split at a space: {command}"
            assert any(str(session) in t for t in tokens), f"no single token carries the whole path: {command}"
        problem_cmds = [c for c in plan.commands if "problem.md" in c]
        assert any(self.LITERAL in shlex.split(c) for c in problem_cmds)

    def test_a_hostile_looking_session_folder_survives_a_real_shell_untouched(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        session = tmp_path / HOSTILE_NAME
        inputs = tmp_path / "in puts"
        inputs.mkdir()
        (inputs / "problem.md").write_text("the problem")
        (inputs / "data set.csv").write_text("a,b\n1,2\n")
        fake.configure(watch_dir=str(session))
        plan = make_start(
            tmp_path, session_dir=session, problem_text=None, problem_path=inputs / "problem.md",
            starting_files=[inputs / "data set.csv"],
        )  # fmt: skip
        run = fake.run(plan, safe_root=tmp_path)
        assert run.ok, run.failed
        assert not list(tmp_path.rglob("PWNED*")), "a path fragment was executed by the shell"
        assert (session / "shared" / "problem.md").read_text() == "the problem"
        assert (session / "shared" / "data set.csv").read_text() == "a,b\n1,2\n"
        mount_sources = {m[0] for c in run.creates + [run.server_run] for m in c["mounts"]}
        assert str(session) in mount_sources or str(session / "shared") in mount_sources
        assert all(src.startswith(str(session)) for src in mount_sources)

    def test_problem_text_with_every_shell_metacharacter_round_trips_byte_for_byte(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        text = "It's \"hard\"; $(touch PWNED) `touch PWNED2` $HOME \\n %s %d\nline two\r\n✓ naïve 日本語\n\n"
        session = session_path(tmp_path)
        fake.configure(watch_dir=str(session))
        run = fake.run(make_start(tmp_path, problem_text=text), safe_root=tmp_path)
        assert run.ok, run.failed
        assert not list(tmp_path.rglob("PWNED*"))
        matches = [p for p in session.rglob("*") if p.is_file() and p.read_bytes() == text.encode()]
        assert matches, "the exact problem text (trailing newlines included) must be written somewhere in the session"

    def test_starting_folders_are_copied_recursively_and_originals_are_untouched(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        src = tmp_path / "my project"
        (src / "sub dir").mkdir(parents=True)
        (src / "sub dir" / "it's.txt").write_text("deep")
        (src / "top.txt").write_text("top")
        os.utime(src / "top.txt", ns=(1_000_000_000, 1_000_000_000))
        before = (src / "top.txt").stat().st_mtime_ns
        session = session_path(tmp_path)
        fake.configure(watch_dir=str(session))
        run = fake.run(make_start(tmp_path, starting_files=[src]), safe_root=tmp_path)
        assert run.ok, run.failed
        copied = {p.relative_to(session / "shared").as_posix() for p in (session / "shared").rglob("*") if p.is_file()}
        assert {"my project/sub dir/it's.txt", "my project/top.txt"} <= copied
        assert (src / "top.txt").read_text() == "top" and (src / "top.txt").stat().st_mtime_ns == before

    def test_a_missing_starting_file_aborts_before_any_docker_resource_exists(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        fake.configure(watch_dir=str(session_path(tmp_path)))
        plan = make_start(tmp_path, starting_files=[tmp_path / "does not exist.txt"])
        run = fake.run(plan, safe_root=tmp_path)
        assert not run.ok
        assert run.docker == []
        assert run.state["containers"] == {} and run.state["networks"] == {}

    def test_stop_and_delete_commands_quote_the_folder_too(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        plan = plan_delete(session_dir=booted.session_dir, remove_folder=True)
        for command in plan.commands:
            tokens = shlex.split(command)
            assert not ({"my", "'session'", "1"} & set(tokens)) or str(booted.session_dir) in tokens


# =====================================================================================================
# 3. start: boot order, containers, networks, server
# =====================================================================================================


def first_seq(entries: list[dict[str, Any]]) -> int:
    return min(e["seq"] for e in entries)


def last_seq(entries: list[dict[str, Any]]) -> int:
    return max(e["seq"] for e in entries)


class TestStartOrdering:
    def test_start_succeeds_on_a_healthy_machine(self, default_boot: Booted) -> None:
        booted = default_boot
        assert len(booted.run.creates) == 2
        assert sorted(c["env"]["BOARD_MODEL"] for c in booted.run.creates) == ["gemini@high", "opus@high"]

    def test_files_are_copied_into_shared_before_the_first_docker_call(self, fake: FakeDocker, tmp_path: Path) -> None:
        src = tmp_path / "in"
        src.mkdir()
        (src / "problem.md").write_text("P")
        (src / "extra.txt").write_text("E")
        booted = boot(fake, tmp_path, problem_text=None, problem_path=src / "problem.md", starting_files=[src / "extra.txt"])
        first_docker = booted.run.docker[0]
        assert {"shared/problem.md", "shared/extra.txt"} <= set(first_docker["watch"])

    def test_agent_directories_exist_on_the_host_before_docker_create_binds_them(self, default_boot: Booted) -> None:
        booted = default_boot
        for create in booted.run.creates:
            assert create["mount_sources"], "agents mount /shared and their transcript folder"
            assert all(ms["exists"] for ms in create["mount_sources"]), (
                "docker would create a missing bind source as root-owned; the launcher must mkdir it first"
            )

    def test_networks_then_agents_then_server_then_preflight_then_keys_then_agent_start(self, default_boot: Booted) -> None:
        run = default_boot.run
        net_creates = run.kind("network create")
        creates, (server,) = run.creates, run.kind("run")
        connects = run.kind("network connect")
        (sentinel,), (handoff,) = run.sentinel_execs[-1:], run.handoffs[-1:]
        starts = run.kind("start")
        assert last_seq(net_creates) < first_seq(creates)
        assert last_seq(creates) < server["seq"]
        assert server["seq"] < sentinel["seq"] < handoff["seq"] < first_seq(starts)
        assert connects and server["seq"] < first_seq(connects) < first_seq(starts)
        assert run.open_execs, "start must mint a page link by default"
        assert last_seq(starts) < first_seq(run.open_execs)
        open_calls = [e for e in run.entries if e["tool"] == "open"]
        assert open_calls, "start must open the browser by default"
        assert last_seq(run.open_execs) < first_seq(open_calls)
        assert [e["kind"] for e in run.docker if e["kind"] in {"rm", "kill", "stop"}] == []

    def test_every_agent_network_exists_before_the_container_that_uses_it_is_created(self, default_boot: Booted) -> None:
        run = default_boot.run
        created_at = {e["name"]: e["seq"] for e in run.kind("network create")}
        for create in run.creates:
            (net,) = create["networks"]
            assert created_at[net] < create["seq"]

    def test_agents_are_started_exactly_once_each_and_the_server_is_never_docker_started(self, default_boot: Booted) -> None:
        booted = default_boot
        assert sorted(booted.run.started) == sorted(booted.agent_containers.values())
        assert booted.server_name not in booted.run.started

    def test_no_agent_is_started_when_the_mount_preflight_fails(self, fake: FakeDocker, tmp_path: Path) -> None:
        fake.configure(mount_mode="empty", watch_dir=str(session_path(tmp_path)))
        run = fake.run(make_start(tmp_path), safe_root=tmp_path)
        assert not run.ok
        assert run.kind("start") == [] and run.handoffs == [] and run.opened == []

    def test_no_agent_is_started_when_the_server_fails_to_run(self, fake: FakeDocker, tmp_path: Path) -> None:
        fake.configure(fail_on="run")
        run = fake.run(make_start(tmp_path), safe_root=tmp_path)
        assert not run.ok
        assert run.kind("start") == [] and run.handoffs == [] and run.opened == []

    def test_no_agent_is_started_when_an_agent_container_cannot_be_created(self, fake: FakeDocker, tmp_path: Path) -> None:
        fake.configure(fail_on="create")
        run = fake.run(make_start(tmp_path), safe_root=tmp_path)
        assert not run.ok
        assert run.kind("run") == [] and run.kind("start") == [] and run.opened == []

    def test_open_browser_false_opts_out_of_browser_open_for_start_and_resume(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        booted = boot(fake, tmp_path, open_browser=False)
        assert booted.run.open_execs == [] and booted.run.opened == []
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        assert fake.run(plan_stop(session_dir=booted.session_dir), safe_root=tmp_path).ok
        fake.configure(watch_dir=str(booted.session_dir))
        resumed = fake.run(
            plan_resume(
                session_dir=booted.session_dir,
                env=dict(HOST_ENV),
                live_server_containers=(),
                open_browser=False,
            ),
            safe_root=tmp_path,
        )
        assert resumed.ok, resumed.failed
        assert resumed.open_execs == [] and resumed.opened == []

    def test_no_compose_anywhere(self, default_boot: Booted) -> None:
        tokens = {t for c in default_boot.plan.commands for t in shlex.split(c)}
        assert not tokens & {"compose", "docker-compose"}


class TestAgentContainers:
    def test_restart_policy_is_no_and_resource_caps_use_the_config_defaults(self, default_boot: Booted) -> None:
        for create in default_boot.run.creates:
            assert flag(create, "--restart") == ["no"]
            assert flag(create, "--memory") == ["4g"]
            assert flag(create, "--cpus") == ["2"]
            assert flag(create, "--pids-limit") == ["512"]

    def test_resource_caps_follow_the_configuration(self, fake: FakeDocker, tmp_path: Path) -> None:
        config = HarnessConfig(memory_limit="6g", cpus="1.5", pids_limit=256)
        for create in boot(fake, tmp_path, config=config).run.creates:
            assert flag(create, "--memory") == ["6g"]
            assert flag(create, "--cpus") == ["1.5"]
            assert flag(create, "--pids-limit") == ["256"]

    def test_images_come_from_the_configuration(self, fake: FakeDocker, tmp_path: Path) -> None:
        config = HarnessConfig(agent_image="my-agent:9", server_image="my-server:9")
        run = boot(fake, tmp_path, config=config).run
        assert {c["image"] for c in run.creates} == {"my-agent:9"}
        assert run.server_run["image"] == "my-server:9"

    def test_each_agent_mounts_only_shared_and_its_own_transcript_folder(self, default_boot: Booted) -> None:
        booted = default_boot
        session = booted.session_dir
        sources_by_agent: dict[str, str] = {}
        for create in booted.run.creates:
            name = create["env"]["BOARD_AGENT_NAME"]
            mounts = {dst: src for src, dst, _ro in create["mounts"]}
            assert len(create["mounts"]) == 2, f"{name} may see exactly two folders, got {mounts}"
            assert mounts.pop("/shared") == str(session / "shared")
            ((_dst, transcript_src),) = mounts.items()
            sources_by_agent[name] = transcript_src
            assert Path(transcript_src).name == name
            assert Path(transcript_src).is_relative_to(session)
        assert len(set(sources_by_agent.values())) == len(sources_by_agent)
        for src in sources_by_agent.values():
            for other in sources_by_agent.values():
                if other != src:
                    assert not Path(other).is_relative_to(Path(src)) and not Path(src).is_relative_to(Path(other))
            assert not (session / "state.db").is_relative_to(Path(src))
            assert not (session / "store").is_relative_to(Path(src))

    def test_nothing_from_the_host_home_or_other_agents_is_reachable(self, default_boot: Booted) -> None:
        booted = default_boot
        for create in booted.run.creates:
            for src, _dst, _ro in create["mounts"]:
                assert Path(src).is_relative_to(booted.session_dir)
                assert ".zsh_secrets" not in src and "state.db" not in src
            assert "/var/run/docker.sock" not in json.dumps(create)

    def test_no_privilege_escalation_and_no_host_namespaces(self, default_boot: Booted) -> None:
        for create in default_boot.run.creates:
            assert "--privileged" not in create["flags"]
            assert "--cap-add" not in create["flags"]
            assert "--security-opt" not in create["flags"]
            assert flag(create, "--pid") == [] and flag(create, "--ipc") == []
            assert flag(create, "--network") not in (["host"], ["bridge"], ["none"])
            assert "--env-file" not in create["flags"]
            assert flag(create, "--publish") == []

    def test_agents_get_identity_and_a_distinct_token_but_never_a_provider_key(self, default_boot: Booted) -> None:
        booted = default_boot
        creates = booted.run.creates
        names = [c["env"]["BOARD_AGENT_NAME"] for c in creates]
        tokens = [c["env"]["BOARD_PROXY_TOKEN"] for c in creates]
        assert len(set(names)) == 2 and all(re.fullmatch(r"[a-z]+", n) for n in names)
        assert all(len(t) >= 24 for t in tokens) and len(set(tokens)) == len(tokens)
        assert not set(tokens) & set(SECRETS.values())
        for create in creates:
            me = create["env"]["BOARD_AGENT_NAME"]
            assert create["env"]["BOARD_OTHER_AGENTS"].split(",") == [n for n in names if n != me]
            assert re.fullmatch(r"(opus|gemini)@high", create["env"]["BOARD_MODEL"])
            assert not any(k.endswith("_API_KEY") for k in create["env"])
            url = create["env"]["BOARD_SERVER_URL"]
            assert re.fullmatch(r"http://[A-Za-z0-9_.-]+:\d+", url), url
            assert "localhost" not in url and "127.0.0.1" not in url, "inside a container localhost is itself"

    def test_agent_names_come_from_the_pool_and_follow_the_rng(self, fake: FakeDocker, tmp_path: Path) -> None:
        from board_harness.core.names import AGENT_NAME_POOL, draw_agent_names

        booted = boot(fake, tmp_path, rng=random.Random(99))
        assert [n for n, _ in booted.roster] == draw_agent_names(2, random.Random(99))
        assert set(n for n, _ in booted.roster) <= set(AGENT_NAME_POOL)

    def test_effort_override_reaches_the_agent_environment(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path, models=["opus@low", "gpt-6.2@xhigh"])
        assert sorted(m for _n, m in booted.roster) == ["gpt-6-2@xhigh", "opus@low"]

    def test_no_secret_value_appears_in_any_argv_environment_or_plan_text(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path, models=["opus", "gemini", "gpt-6.1"])
        # the only call allowed to carry key material is the stdin of the hand-off exec
        scrubbed = json.dumps(
            [{k: v for k, v in e.items() if k != "stdin"} for e in booted.run.entries], ensure_ascii=False
        )
        for value in [*SECRETS.values(), HOST_ENV["ZSH_OTHER_SECRET"]]:
            assert value not in scrubbed
            assert value not in "\n".join(booted.plan.commands)
            assert value not in booted.plan.model_dump_json()


class TestNetworks:
    @pytest.mark.parametrize("mode", ["open", "closed"])
    def test_every_agent_has_its_own_dedicated_network_and_never_shares_one(
        self, fake: FakeDocker, tmp_path: Path, mode: str
    ) -> None:
        booted = boot(fake, tmp_path, models=["opus", "gemini", "gpt-6.1", "gpt-6.2"], network_mode=mode)
        agent_nets = [c["networks"] for c in booted.run.creates]
        assert all(len(nets) == 1 for nets in agent_nets), "an agent must sit on exactly one network"
        flat = [n[0] for n in agent_nets]
        assert len(flat) == 4 and len(set(flat)) == 4, "no two agents may share a bridge"
        assert not set(flat) & {"bridge", "host", "none"}
        server_net = booted.run.server_run["networks"]
        assert len(server_net) == 1 and server_net[0] not in flat

    def test_closed_mode_agent_networks_are_internal_and_the_servers_own_egress_network_is_not(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        run = boot(fake, tmp_path, network_mode="closed").run
        nets = {e["name"]: e["internal"] for e in run.kind("network create")}
        for create in run.creates:
            assert nets[create["networks"][0]] is True
        (egress,) = run.server_run["networks"]
        assert nets[egress] is False

    def test_open_mode_agent_networks_are_standard_egress_bridges(self, fake: FakeDocker, tmp_path: Path) -> None:
        run = boot(fake, tmp_path, network_mode="open").run
        nets = {e["name"]: e["internal"] for e in run.kind("network create")}
        assert all(nets[c["networks"][0]] is False for c in run.creates)
        assert not any(e["internal"] for e in run.kind("network create"))

    @pytest.mark.parametrize("mode", ["open", "closed"])
    def test_the_server_joins_every_agent_network_under_a_name_the_agent_can_resolve(
        self, fake: FakeDocker, tmp_path: Path, mode: str
    ) -> None:
        run = boot(fake, tmp_path, network_mode=mode).run
        server = run.server_run
        connects = {e["network"]: e for e in run.kind("network connect") if e["container"] == server["name"]}
        for create in run.creates:
            net = create["networks"][0]
            assert net in connects, "server must be attached to each agent's network"
            host = create["env"]["BOARD_SERVER_URL"].split("//")[1].split(":")[0]
            reachable_as = {server["name"], *connects[net]["aliases"]}
            assert host in reachable_as, f"agent resolves {host!r} but server is only {reachable_as} on {net}"

    def test_network_mode_is_validated(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            make_start(tmp_path, network_mode="airgapped")


class TestServerContainer:
    def test_runs_detached_with_rm_and_carries_the_live_session_label(self, default_boot: Booted) -> None:
        server = default_boot.run.server_run
        assert flag(server, "--detach") == [True]
        assert flag(server, "--rm") == [True]
        assert server["labels"].get("board-harness.role") == "server"
        assert server["name"]

    def test_never_gets_the_docker_socket_or_privileges(self, default_boot: Booted) -> None:
        booted = default_boot
        server = booted.run.server_run
        blob = json.dumps(server)
        assert "docker.sock" not in blob and "docker.sock" not in "\n".join(booted.plan.commands)
        for banned in ("--privileged", "--cap-add", "--pid", "--ipc", "--env-file", "--volumes-from"):
            assert banned not in server["flags"]
        assert flag(server, "--restart") in ([], ["no"])

    def test_has_no_api_key_in_its_environment_flags_even_via_inherited_variables(self, default_boot: Booted) -> None:
        server = default_boot.run.server_run
        assert not any("KEY" in k.upper() or "SECRET" in k.upper() for k in server["env"])
        assert not any(v and any(s in v for s in SECRETS.values()) for v in server["env"].values())
        assert not any(isinstance(v, str) and any(s in v for s in SECRETS.values()) for v in json.loads(json.dumps(server["flags"])).values())

    def test_mounts_the_session_folder_and_nothing_wider(self, default_boot: Booted) -> None:
        booted = default_boot
        sources = [src for src, _dst, _ro in booted.run.server_run["mounts"]]
        assert str(booted.session_dir) in sources
        assert all(Path(s).is_relative_to(booted.session_dir) for s in sources)

    def test_published_ports_bind_to_loopback_only(self, default_boot: Booted) -> None:
        server = default_boot.run.server_run
        publishes = flag(server, "--publish")
        assert publishes, "the page must be reachable from the Mac"
        assert all(re.match(r"(127\.0\.0\.1|\[::1\]):", p) for p in publishes), publishes

    def test_server_gets_its_own_egress_network_before_agent_networks_are_joined(self, default_boot: Booted) -> None:
        run = default_boot.run
        assert len(run.server_run["networks"]) == 1
        assert run.server_run["networks"][0] in {e["name"] for e in run.kind("network create")}


# =====================================================================================================
# 4. Sentinel preflight
# =====================================================================================================


class TestSentinelPreflight:
    def test_sentinel_file_with_the_nonce_exists_before_the_check_and_is_removed_afterwards(self, default_boot: Booted) -> None:
        booted = default_boot
        nonce = booted.plan.sentinel_nonce
        assert nonce
        check = booted.run.sentinel_execs[-1]
        assert any(content.strip() == nonce for content in check["watch"].values())
        leftovers = [p for p in booted.session_dir.rglob("*") if p.is_file() and nonce in p.read_text(errors="ignore")]
        assert leftovers == [], "the sentinel is temporary"

    def test_the_server_must_see_the_nonce_through_its_mount(self, default_boot: Booted) -> None:
        run = default_boot.run
        server = run.server_run
        check = run.sentinel_execs[-1]
        assert check["container"] == server["name"]
        assert check["interactive"] is False

    def test_empty_mount_such_as_an_unshared_drive_fails_fast_with_a_helpful_message(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        fake.configure(mount_mode="empty", watch_dir=str(session_path(tmp_path)))
        run = fake.run(make_start(tmp_path), safe_root=tmp_path)
        failed = run.failed
        assert failed is not None
        assert re.search(r"mount|file sharing|shared paths|sentinel", failed.stderr, re.I), failed.stderr
        assert run.handoffs == [] and run.kind("start") == []
        assert failed.index == len(run.results) - 1, "nothing may run after the failed preflight"

    def test_a_mount_that_shows_stale_content_is_not_good_enough(self, fake: FakeDocker, tmp_path: Path) -> None:
        fake.configure(mount_mode="stale", watch_dir=str(session_path(tmp_path)))
        run = fake.run(make_start(tmp_path), safe_root=tmp_path)
        assert run.failed is not None
        assert run.handoffs == [] and run.kind("start") == []

    def test_a_server_that_is_not_running_fails_the_preflight(self, fake: FakeDocker, tmp_path: Path) -> None:
        fake.configure(fail_on="run")
        run = fake.run(make_start(tmp_path), safe_root=tmp_path)
        assert run.failed is not None and run.sentinel_execs == []


# =====================================================================================================
# 5. Key hand-off
# =====================================================================================================

TRICKY_KEYS = {
    "plain": "sk-ant-api03-AbC_dEf-123",
    "base64ish": "AIzaSy+/=abc.def_ghi-JKL",
    "dollar": "pa$$word$HOME${PATH}`id`$(id)",
    "quotes": 'ab"cd\'ef\\gh',
    "unicode": "clé-日本語-✓",
}


class TestKeyHandoff:
    def test_payload_is_json_with_exactly_the_required_keys_and_nothing_else(self, default_boot: Booted) -> None:
        run = default_boot.run
        (handoff,) = run.handoffs
        assert handoff["container"] == run.server_run["name"]
        assert json.loads(handoff["stdin"]) == {
            "ANTHROPIC_API_KEY": SECRETS["ANTHROPIC_API_KEY"],
            "GEMINI_API_KEY": SECRETS["GEMINI_API_KEY"],
        }

    def test_openrouter_key_is_included_only_when_an_openrouter_agent_exists(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        run = boot(fake, tmp_path, models=["opus", "gpt-6.1", "gpt-6.2"]).run
        assert set(json.loads(run.handoffs[0]["stdin"])) == {"ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"}

    @pytest.mark.parametrize("label", list(TRICKY_KEYS))
    def test_awkward_key_characters_survive_the_shell_and_json_exactly(
        self, fake: FakeDocker, tmp_path: Path, label: str
    ) -> None:
        env = {**HOST_ENV, "GEMINI_API_KEY": TRICKY_KEYS[label]}
        fake.configure(watch_dir=str(session_path(tmp_path)))
        run = fake.run(make_start(tmp_path, env=env), env=env, safe_root=tmp_path)
        assert run.ok, run.failed
        assert json.loads(run.handoffs[-1]["stdin"])["GEMINI_API_KEY"] == TRICKY_KEYS[label]

    def test_the_command_references_the_environment_and_names_the_unix_socket(self, tmp_path: Path) -> None:
        plan = make_start(tmp_path)
        command = next(c for c in plan.commands if "exec" in c and " -i" in c)
        assert re.search(r"/[\w./-]+\.sock\b", command), "hand-off must name the server's unix socket path"
        assert "ANTHROPIC_API_KEY" in command and "GEMINI_API_KEY" in command
        assert not any(v in command for v in SECRETS.values())

    def test_hand_off_retries_while_the_servers_socket_is_not_ready_yet(self, fake: FakeDocker, tmp_path: Path) -> None:
        fake.configure(exec_i_failures=3, watch_dir=str(session_path(tmp_path)))
        run = fake.run(make_start(tmp_path), safe_root=tmp_path)
        assert run.ok, run.failed
        attempts = run.handoffs
        assert len(attempts) == 4
        assert {a["stdin"] for a in attempts} == {attempts[0]["stdin"]}, "each retry must resend the full payload"
        assert json.loads(attempts[-1]["stdin"])["ANTHROPIC_API_KEY"] == SECRETS["ANTHROPIC_API_KEY"]

    def test_hand_off_gives_up_in_bounded_time_and_never_starts_agents(self, fake: FakeDocker, tmp_path: Path) -> None:
        fake.configure(exec_i_always_fail=True, watch_dir=str(session_path(tmp_path)))
        run = fake.run(make_start(tmp_path), safe_root=tmp_path)
        assert run.failed is not None
        assert 2 <= len(run.handoffs) <= 200
        assert run.kind("start") == []
        assert run.failed.stderr.strip(), "the user must be told why the start failed"

    def test_keys_are_never_written_to_disk(self, default_boot: Booted) -> None:
        booted = default_boot
        for root in (booted.session_dir, booted.fake.home, booted.root / "External SSD"):
            for path in root.rglob("*"):
                if path.is_file():
                    data = path.read_bytes()
                    assert not any(v.encode() in data for v in SECRETS.values()), path


# =====================================================================================================
# 6. resume
# =====================================================================================================


class TestResume:
    def resume_after_stop(self, fake: FakeDocker, tmp_path: Path, **overrides: Any) -> tuple[Booted, PlanRun]:
        booted = boot(fake, tmp_path, **overrides)
        seed_session_db(booted.session_dir, SESSION_ID, overrides.get("network_mode", "open"), booted.roster)
        stop = fake.run(plan_stop(session_dir=booted.session_dir), safe_root=tmp_path)
        assert stop.ok, stop.failed
        plan = plan_resume(session_dir=booted.session_dir, env=dict(HOST_ENV), live_server_containers=())
        assert plan.action == "resume"
        fake.configure(watch_dir=str(booted.session_dir))
        return booted, fake.run(plan, safe_root=tmp_path)

    def test_resume_boots_a_fresh_server_then_checks_the_mount_then_delivers_keys_then_starts_existing_agents(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        booted, run = self.resume_after_stop(fake, tmp_path)
        assert run.ok, run.failed
        server = run.server_run
        assert flag(server, "--detach") == [True] and flag(server, "--rm") == [True]
        assert server["name"] == booted.server_name
        connects = run.kind("network connect")
        (check,), (handoff,) = run.sentinel_execs[-1:], run.handoffs[-1:]
        assert server["seq"] < first_seq(connects)
        assert server["seq"] < check["seq"] < handoff["seq"] < first_seq(run.kind("start"))
        assert sorted(run.started) == sorted(booted.agent_containers.values())
        assert run.open_execs, "resume must mint a page link by default"
        assert last_seq(run.kind("start")) < first_seq(run.open_execs)
        open_calls = [e for e in run.entries if e["tool"] == "open"]
        assert open_calls, "resume must open the browser by default"
        assert last_seq(run.open_execs) < first_seq(open_calls)

    def test_resume_never_recreates_or_removes_agent_containers_so_installed_packages_survive(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        _booted, run = self.resume_after_stop(fake, tmp_path)
        forbidden = {"create", "rm", "kill", "network create", "network rm", "cp", "stop"}
        assert forbidden.isdisjoint({e["kind"] for e in run.docker})

    def test_resume_leaves_shared_files_and_transcripts_alone(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        marker = booted.session_dir / "shared" / "work.txt"
        marker.write_text("agent output")
        transcript = booted.session_dir / "transcripts" / booted.roster[0][0] / "transcript.json"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text("{}")
        fake.run(plan_stop(session_dir=booted.session_dir), safe_root=tmp_path)
        fake.configure(watch_dir=str(booted.session_dir))
        run = fake.run(
            plan_resume(session_dir=booted.session_dir, env=dict(HOST_ENV), live_server_containers=()),
            safe_root=tmp_path,
        )
        assert run.ok, run.failed
        assert marker.read_text() == "agent output" and transcript.read_text() == "{}"

    def test_resume_mount_preflight_failure_starts_nothing(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        fake.run(plan_stop(session_dir=booted.session_dir), safe_root=tmp_path)
        fake.configure(mount_mode="empty", watch_dir=str(booted.session_dir))
        run = fake.run(
            plan_resume(session_dir=booted.session_dir, env=dict(HOST_ENV), live_server_containers=()), safe_root=tmp_path
        )
        assert run.failed is not None and run.kind("start") == [] and run.handoffs == []

    def test_resume_uses_a_new_sentinel_nonce_each_time(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        a = plan_resume(session_dir=booted.session_dir, env=dict(HOST_ENV), live_server_containers=())
        b = plan_resume(session_dir=booted.session_dir, env=dict(HOST_ENV), live_server_containers=())
        assert a.sentinel_nonce and a.sentinel_nonce != b.sentinel_nonce

    def test_resume_handoff_carries_only_the_required_keys(self, fake: FakeDocker, tmp_path: Path) -> None:
        _booted, run = self.resume_after_stop(fake, tmp_path, models=["opus", "gpt-6.1"])
        assert set(json.loads(run.handoffs[-1]["stdin"])) == {"ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"}

    def test_resume_works_for_closed_sessions_too(self, fake: FakeDocker, tmp_path: Path) -> None:
        _booted, run = self.resume_after_stop(fake, tmp_path, network_mode="closed")
        assert run.ok, run.failed


# =====================================================================================================
# 7. stop / restart / open / delete
# =====================================================================================================


class TestStop:
    def test_stop_stops_every_agent_and_the_server_and_removes_nothing_else(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        plan = plan_stop(session_dir=booted.session_dir)
        assert plan.action == "stop" and plan.session_id == SESSION_ID
        run = fake.run(plan, safe_root=tmp_path)
        assert run.ok, run.failed
        stopped = {n for e in run.kind("stop") for n in e["names"]}
        assert stopped == {*booted.agent_containers.values(), booted.server_name}
        assert {"rm", "network rm", "create", "run"}.isdisjoint({e["kind"] for e in run.docker})

    def test_stopped_agents_still_exist_with_their_networks_but_the_server_is_gone(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        run = fake.run(plan_stop(session_dir=booted.session_dir), safe_root=tmp_path)
        containers = run.state["containers"]
        assert set(containers) == set(booted.agent_containers.values())
        assert all(not c["running"] for c in containers.values())
        assert run.state["networks"], "agent containers still reference their networks"

    def test_stop_is_idempotent_and_tolerates_a_server_that_already_exited_via_rm(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        plan = plan_stop(session_dir=booted.session_dir)
        assert fake.run(plan, safe_root=tmp_path).ok
        again = fake.run(plan, safe_root=tmp_path)
        assert again.ok, f"second stop must not fail: {again.failed}"

    def test_stop_still_stops_the_agents_when_the_server_is_already_gone(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        fake.run(plan_stop(session_dir=booted.session_dir), safe_root=tmp_path)
        fake.run(
            plan_resume(session_dir=booted.session_dir, env=dict(HOST_ENV), live_server_containers=()), safe_root=tmp_path
        )
        # simulate the page's "stop": the server exits (--rm removes it) while agents are told to exit by it
        fake.configure()
        state = json.loads(fake.state.read_text())
        state["containers"].pop(booted.server_name)
        fake.state.write_text(json.dumps(state))
        run = fake.run(plan_stop(session_dir=booted.session_dir), safe_root=tmp_path)
        assert run.ok, run.failed
        assert all(not c["running"] for c in run.state["containers"].values())


class TestRestart:
    def test_restart_starts_only_that_agents_container(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        victim = booted.roster[0][0]
        plan = plan_restart(session_dir=booted.session_dir, agent_name=victim)
        assert plan.action == "restart"
        run = fake.run(plan, safe_root=tmp_path)
        assert run.ok, run.failed
        assert run.started == [booted.agent_containers[victim]]
        assert {"create", "rm", "run", "stop", "kill", "network create", "network rm"}.isdisjoint(
            {e["kind"] for e in run.docker}
        )

    def test_restart_brings_back_a_container_that_died_externally(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        victim = booted.roster[1][0]
        state = json.loads(fake.state.read_text())
        state["containers"][booted.agent_containers[victim]]["running"] = False
        fake.state.write_text(json.dumps(state))
        run = fake.run(plan_restart(session_dir=booted.session_dir, agent_name=victim), safe_root=tmp_path)
        assert run.ok and run.state["containers"][booted.agent_containers[victim]]["running"] is True

    def test_restart_of_an_unknown_agent_is_refused(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        with pytest.raises(ValueError, match="nobody"):
            plan_restart(session_dir=booted.session_dir, agent_name="nobody")

    def test_any_extra_command_only_talks_to_the_server_container(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        run = fake.run(plan_restart(session_dir=booted.session_dir, agent_name=booted.roster[0][0]), safe_root=tmp_path)
        assert all(e["container"] == booted.server_name for e in run.kind("exec"))


class TestOpen:
    def test_open_asks_the_server_for_a_fresh_link_and_hands_it_to_the_browser_unmangled(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        url = "http://localhost:54321/?a=1&b=2#nonce_ABC-123"
        fake.configure(exec_stdout=url + "\n")
        plan = plan_open(session_dir=booted.session_dir)
        assert plan.action == "open"
        run = fake.run(plan, safe_root=tmp_path)
        assert run.ok, run.failed
        assert [e["container"] for e in run.kind("exec")] == [booted.server_name]
        assert run.opened == [[url]], "fragment and & must reach the browser intact, without the trailing newline"
        assert {"create", "run", "start", "rm", "stop"}.isdisjoint({e["kind"] for e in run.docker})

    def test_open_does_not_open_anything_when_the_server_is_not_running(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        fake.run(plan_stop(session_dir=booted.session_dir), safe_root=tmp_path)
        run = fake.run(plan_open(session_dir=booted.session_dir), safe_root=tmp_path)
        assert run.failed is not None
        assert run.opened == []


class TestDelete:
    def test_delete_removes_containers_then_networks_without_ever_starting_a_server(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "closed", booted.roster)
        fake.run(plan_stop(session_dir=booted.session_dir), safe_root=tmp_path)
        plan = plan_delete(session_dir=booted.session_dir, remove_folder=False)
        assert plan.action == "delete"
        run = fake.run(plan, safe_root=tmp_path)
        assert run.ok, f"delete must tolerate the already-removed server container: {run.failed}"
        assert run.state["containers"] == {} and run.state["networks"] == {}
        assert {"run", "start", "exec", "create"}.isdisjoint({e["kind"] for e in run.docker})
        rm_at = last_seq(run.kind("rm"))
        assert rm_at < first_seq(run.kind("network rm")), "networks cannot be removed while containers are attached"
        assert booted.session_dir.is_dir(), "the folder stays unless the user confirmed"

    def test_delete_with_confirmation_removes_the_folder_even_when_the_path_is_hostile(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        session = tmp_path / HOSTILE_NAME
        booted = boot(fake, tmp_path, session_dir=session)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        (tmp_path / "bystander").mkdir()
        run = fake.run(plan_delete(session_dir=session, remove_folder=True), safe_root=tmp_path)
        assert run.ok, run.failed
        assert not session.exists()
        assert (tmp_path / "bystander").is_dir()
        assert not list(tmp_path.rglob("PWNED*"))

    def test_delete_removes_a_running_session_too(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        run = fake.run(plan_delete(session_dir=booted.session_dir, remove_folder=False), safe_root=tmp_path)
        assert run.ok, run.failed
        assert run.state["containers"] == {} and run.state["networks"] == {}

    def test_delete_works_after_a_start_that_failed_before_the_server_ever_wrote_state_db(
        self, fake: FakeDocker, tmp_path: Path
    ) -> None:
        fake.configure(mount_mode="empty", watch_dir=str(session_path(tmp_path)))
        kwargs = start_kwargs(tmp_path)
        failed = fake.run(plan_start(**kwargs), safe_root=tmp_path)
        assert failed.failed is not None and failed.state["containers"], "a half-started session leaves resources"
        assert not (Path(kwargs["session_dir"]) / "state.db").exists()
        fake.configure(mount_mode="ok")
        run = fake.run(plan_delete(session_dir=kwargs["session_dir"], remove_folder=True), safe_root=tmp_path)
        assert run.ok, run.failed
        assert run.state["containers"] == {} and run.state["networks"] == {}
        assert not Path(kwargs["session_dir"]).exists()

    def test_delete_of_a_session_that_is_already_clean_is_not_an_error(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path)
        seed_session_db(booted.session_dir, SESSION_ID, "open", booted.roster)
        plan = plan_delete(session_dir=booted.session_dir, remove_folder=False)
        assert fake.run(plan, safe_root=tmp_path).ok
        assert fake.run(plan, safe_root=tmp_path).ok


class TestFullLifecycleAgainstTheFake:
    def test_start_stop_resume_stop_delete_leaves_nothing_behind(self, fake: FakeDocker, tmp_path: Path) -> None:
        booted = boot(fake, tmp_path, network_mode="closed")
        seed_session_db(booted.session_dir, SESSION_ID, "closed", booted.roster)
        containers_after_start = set(fake.run(plan_stop(session_dir=booted.session_dir), safe_root=tmp_path).state["containers"])
        fake.configure(watch_dir=str(booted.session_dir))
        resumed = fake.run(
            plan_resume(session_dir=booted.session_dir, env=dict(HOST_ENV), live_server_containers=()), safe_root=tmp_path
        )
        assert resumed.ok, resumed.failed
        assert set(resumed.state["containers"]) == containers_after_start | {booted.server_name}
        fake.run(plan_stop(session_dir=booted.session_dir), safe_root=tmp_path)
        deleted = fake.run(plan_delete(session_dir=booted.session_dir, remove_folder=True), safe_root=tmp_path)
        assert deleted.ok, deleted.failed
        assert deleted.state["containers"] == {} and deleted.state["networks"] == {}
        assert not booted.session_dir.exists()


# =====================================================================================================
# 8. LIVE Docker tests (real daemon, stand-in image derived from the local python:3.12-slim)
# =====================================================================================================

BASE_IMAGE = "python:3.12-slim"

STANDIN_PY = r'''
import hashlib, json, os, socket, stat, sys, threading, time

def listen(port):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port)); s.listen(64)
    while True:
        c, _ = s.accept(); c.close()

if os.environ.get("BOARD_AGENT_NAME"):
    threading.Thread(target=listen, args=(9999,), daemon=True).start()
    print("AGENT-UP", flush=True)
    time.sleep(3600)
threading.Thread(target=listen, args=(int(os.environ["BH_STANDIN_PORT"]),), daemon=True).start()
path = os.environ["BH_STANDIN_SOCKET"]
os.makedirs(os.path.dirname(path), exist_ok=True)
if os.path.exists(path):
    os.unlink(path)
srv = socket.socket(socket.AF_UNIX)
srv.bind(path)
os.chmod(path, 0o600)
mode = stat.S_IMODE(os.stat(path).st_mode)
srv.listen(1)
print("SOCKET-READY", oct(mode), flush=True)
conn, _ = srv.accept()
data = b""
while True:
    chunk = conn.recv(65536)
    if not chunk:
        break
    data += chunk
conn.close(); srv.close(); os.unlink(path)
KEYS = json.loads(data.decode("utf-8"))
print("KEYS " + json.dumps({
    "names": sorted(KEYS),
    "sha256": {k: hashlib.sha256(v.encode()).hexdigest() for k, v in KEYS.items()},
    "socket_mode": oct(mode), "socket_exists_after": os.path.exists(path), "received_at_ns": time.time_ns(),
}), flush=True)
time.sleep(3600)
'''


def docker_cli(*args: str, timeout: float = 120, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, input=input_text)


@pytest.fixture(scope="session")
def docker_ready() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not installed")
    try:
        info = docker_cli("info", "--format", "{{.ServerVersion}}", timeout=20)
        image = docker_cli("image", "inspect", BASE_IMAGE, timeout=20)
    except subprocess.TimeoutExpired:
        pytest.skip("docker daemon not responding")
    if info.returncode != 0:
        pytest.skip(f"docker daemon unavailable: {info.stderr.strip()[:200]}")
    if image.returncode != 0:
        pytest.skip(f"{BASE_IMAGE} is not present locally (tests never pull images)")


def probe_internet(host: str = "1.1.1.1", port: int = 443) -> bool:
    try:
        with socket.create_connection((host, port), timeout=3):
            return True
    except OSError:
        return False


@dataclass
class StandIn:
    image: str
    socket_path: str
    port: int


@pytest.fixture(scope="module")
def standin_image(docker_ready: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[StandIn]:
    """A server+agent stand-in image honouring the in-container interface the launcher tests specify."""
    # Plan once against the fake to learn the socket path and server port the real plan commits to.
    probe_dir = tmp_path_factory.mktemp("probe")
    probe_fake = FakeDocker(probe_dir / "fake")
    probe_session = probe_dir / "s"
    probe_fake.configure(watch_dir=str(probe_session))
    probe = fake_boot_for_probe(probe_fake, probe_session)
    command = next(c for c in probe.commands if re.search(r"\bexec\b", c) and " -i" in c)
    sock = re.search(r"(/[\w./-]+\.sock)\b", command)
    assert sock, "the key hand-off command must name the server's unix socket path (*.sock)"
    url = next(e for e in probe.entries if e["kind"] == "create")["env"]["BOARD_SERVER_URL"]
    port = int(url.rsplit(":", 1)[1])

    ctx = tmp_path_factory.mktemp("standin-ctx")
    (ctx / "standin.py").write_text(STANDIN_PY)
    cli_shim = ctx / "board-harness-cli"
    cli_shim.write_text(
        f"#!/bin/sh\nif [ \"${{1:-}}\" = open ]; then echo http://localhost:{port}/#standin; exit 0; fi\nexit 0\n",
        encoding="utf-8",
    )
    cli_shim.chmod(0o755)
    (ctx / "Dockerfile").write_text(
        textwrap.dedent(
            f"""\
            FROM {BASE_IMAGE}
            ENV BH_STANDIN_SOCKET={sock.group(1)} BH_STANDIN_PORT={port}
            COPY standin.py /standin.py
            COPY board-harness-cli /usr/local/bin/board-harness-cli
            ENTRYPOINT ["python3", "-u", "/standin.py"]
            """
        )
    )
    tag = f"bhtest-standin:{uuid.uuid4().hex[:8]}"
    build = docker_cli("build", "-q", "-t", tag, str(ctx), timeout=240)
    if build.returncode != 0:
        pytest.skip(f"cannot build the stand-in image offline: {build.stderr.strip()[-300:]}")
    yield StandIn(tag, sock.group(1), port)
    docker_cli("image", "rm", "-f", tag, timeout=60)


@dataclass
class ProbeResult:
    commands: list[str]
    entries: list[dict[str, Any]]


def fake_boot_for_probe(fake_docker: FakeDocker, session: Path) -> ProbeResult:
    plan = plan_start(
        session_dir=session,
        session_id="bhprobe",
        problem_text="p",
        env=dict(HOST_ENV),
        rng=random.Random(1),
    )
    run = fake_docker.run(plan, safe_root=session.parent)
    assert run.ok, run.failed
    return ProbeResult(plan.commands, run.entries)


def run_plan_for_real(plan: LauncherPlan, env: dict[str, str], *, tamper: Any = None) -> tuple[int | None, list[CmdResult]]:
    """Run commands through ``sh -c`` against the real docker CLI; returns (failed index or None, results)."""
    results: list[CmdResult] = []
    for index, command in enumerate(plan.commands):
        if tamper is not None:
            command = tamper(index, command)
        proc = subprocess.run(
            ["sh", "-c", command],
            env={**os.environ, "BOARD_HARNESS_NO_OPEN": "1", **env},
            capture_output=True,
            text=True,
            timeout=180,
        )
        results.append(CmdResult(index, command, proc.returncode, proc.stdout, proc.stderr))
        if proc.returncode != 0:
            return index, results
    return None, results


def inspect_container(name: str) -> dict[str, Any]:
    out = docker_cli("inspect", name)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)[0]


def container_logs(name: str) -> str:
    out = docker_cli("logs", name)
    return out.stdout + out.stderr


def wait_for_log(name: str, needle: str, timeout: float = 20) -> str:
    deadline = time.monotonic() + timeout
    text = ""
    while time.monotonic() < deadline:
        text = container_logs(name)
        if needle in text:
            return text
        time.sleep(0.2)
    pytest.fail(f"{name} never logged {needle!r}; logs:\n{text}")


def tcp_probe(container: str, host: str, port: int, timeout: float = 3) -> bool:
    code = f"import socket; s=socket.socket(); s.settimeout({timeout}); s.connect(({host!r}, {port})); print('CONNECTED')"
    out = docker_cli("exec", container, "python3", "-c", code, timeout=timeout + 20)
    return out.returncode == 0 and "CONNECTED" in out.stdout


def dns_resolves(container: str, host: str) -> bool:
    code = f"import socket; socket.gethostbyname({host!r}); print('RESOLVED')"
    out = docker_cli("exec", container, "python3", "-c", code, timeout=30)
    return out.returncode == 0 and "RESOLVED" in out.stdout


@dataclass
class Planned:
    """Every Docker resource a start plan commits to, read statically from the plan's own commands."""

    server: str
    agents: dict[str, str]  # BOARD_AGENT_NAME -> container name
    models: dict[str, str]  # BOARD_AGENT_NAME -> BOARD_MODEL
    networks: list[str]

    @property
    def containers(self) -> list[str]:
        return [self.server, *self.agents.values()]


def planned_resources(plan: LauncherPlan) -> Planned:
    server = ""
    agents: dict[str, str] = {}
    models: dict[str, str] = {}
    networks: list[str] = []
    for command in plan.commands:
        try:
            tokens = shlex.split(command)
        except ValueError:
            continue
        if tokens[:2] == ["docker", "network"] and tokens[2:3] == ["create"]:
            networks.append(tokens[-1])
        if tokens[:2] not in (["docker", "create"], ["docker", "run"]):
            continue
        name = next((t.split("=", 1)[1] for t in tokens if t.startswith("--name=")), None)
        if name is None and "--name" in tokens:
            name = tokens[tokens.index("--name") + 1]
        env = dict(
            pair.split("=", 1)
            for flag_, pair in zip(tokens, tokens[1:], strict=False)
            if flag_ in ("-e", "--env") and "=" in pair
        )
        if tokens[1] == "run":
            server = name or ""
        elif name:
            agents[env["BOARD_AGENT_NAME"]] = name
            models[env["BOARD_AGENT_NAME"]] = env["BOARD_MODEL"]
    return Planned(server, agents, models, networks)


def wait_until_gone(container: str, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        listing = docker_cli("ps", "-a", "--filter", f"name=^/{container}$", "--format", "{{.Names}}").stdout.strip()
        if not listing:
            return
        time.sleep(0.3)
    pytest.fail(f"{container} was never removed (a --rm server must vanish once it exits)")


def container_state(container: str) -> str:
    out = docker_cli("inspect", "-f", "{{.State.Status}}", container)
    return out.stdout.strip() if out.returncode == 0 else "absent"


def force_cleanup(plan: LauncherPlan) -> None:
    planned = planned_resources(plan)
    if planned.containers:
        docker_cli("rm", "-f", *planned.containers, timeout=120)
    if planned.networks:
        docker_cli("network", "rm", *planned.networks, timeout=60)


@dataclass
class LiveSession:
    plan: LauncherPlan
    session_dir: Path
    config: HarnessConfig
    mode: str
    env: dict[str, str]
    planned: Planned
    keys_log: str = ""
    start_results: list[CmdResult] = field(default_factory=list)

    @property
    def agents(self) -> dict[str, str]:
        return self.planned.agents

    @property
    def server(self) -> str:
        return self.planned.server

    @property
    def networks(self) -> list[str]:
        return self.planned.networks


@pytest.fixture(scope="module", params=["open", "closed"])
def live_session(
    request: pytest.FixtureRequest, standin_image: StandIn, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[LiveSession]:
    mode: str = request.param
    base = tmp_path_factory.mktemp(f"live-{mode}")
    session_dir = base / "space dir" / "my 'session' 1"
    session_id = f"bhlive{uuid.uuid4().hex[:8]}"
    config = HarnessConfig(server_image=standin_image.image, agent_image=standin_image.image)
    plan = plan_start(
        session_dir=session_dir,
        session_id=session_id,
        models=["opus", "gemini", "gpt-6.1"],
        network_mode=mode,
        problem_text="live problem",
        env=dict(HOST_ENV),
        live_server_containers=(),
        config=config,
        rng=random.Random(5),
    )
    planned = planned_resources(plan)
    try:
        failed_at, results = run_plan_for_real(plan, dict(HOST_ENV))
        assert failed_at is None, f"live start failed at {failed_at}: {results[-1].stderr}"
        live = LiveSession(plan, session_dir, config, mode, dict(HOST_ENV), planned, start_results=results)
        live.keys_log = wait_for_log(planned.server, "KEYS ")
        seed_session_db(session_dir, session_id, mode, list(planned.models.items()))
        yield live
    finally:
        with contextlib.suppress(Exception):
            run_plan_for_real(plan_stop(session_dir=session_dir), dict(HOST_ENV))
            run_plan_for_real(plan_delete(session_dir=session_dir, remove_folder=True), dict(HOST_ENV))
        force_cleanup(plan)


@pytest.mark.docker
class TestLiveStartTopology:
    def test_server_and_agents_run_and_the_server_is_removed_automatically_on_exit(self, live_session: LiveSession) -> None:
        server = inspect_container(live_session.server)
        assert server["State"]["Running"] is True
        assert server["HostConfig"]["AutoRemove"] is True
        for name in live_session.agents.values():
            agent = inspect_container(name)
            assert agent["State"]["Running"] is True
            assert agent["HostConfig"]["AutoRemove"] is False
            assert agent["HostConfig"]["RestartPolicy"]["Name"] in ("no", "")

    def test_real_docker_accepted_and_applied_the_resource_caps(self, live_session: LiveSession) -> None:
        for name in live_session.agents.values():
            host = inspect_container(name)["HostConfig"]
            assert host["Memory"] == 4 * 1024**3
            assert host["NanoCpus"] == 2 * 10**9
            assert host["PidsLimit"] == 512

    def test_agents_see_exactly_shared_and_their_own_transcript_folder(self, live_session: LiveSession) -> None:
        for agent, name in live_session.agents.items():
            mounts = {m["Destination"]: m["Source"] for m in inspect_container(name)["Mounts"]}
            assert len(mounts) == 2 and "/shared" in mounts
            others = [d for d in mounts if d != "/shared"]
            assert Path(mounts[others[0]]).name == agent
            ls = docker_cli("exec", name, "sh", "-c", "ls -A /shared; ls -A " + shlex.quote(others[0]))
            assert "state.db" not in ls.stdout
        assert (live_session.session_dir / "shared").is_dir()

    def test_server_has_no_docker_socket_and_only_loopback_port_bindings(self, live_session: LiveSession) -> None:
        server = inspect_container(live_session.server)
        assert all("docker.sock" not in m["Source"] for m in server["Mounts"])
        for bindings in (server["HostConfig"]["PortBindings"] or {}).values():
            assert all(b["HostIp"] in ("127.0.0.1", "::1") for b in bindings)

    def test_inspect_of_every_resource_shows_zero_key_substrings(self, live_session: LiveSession) -> None:
        names = [live_session.server, *live_session.agents.values()]
        blob = docker_cli("inspect", *names, *live_session.networks).stdout
        assert blob.strip().startswith("[")
        for value in [*SECRETS.values(), HOST_ENV["ZSH_OTHER_SECRET"]]:
            assert value not in blob
        assert not any(value in live_session.plan.model_dump_json() for value in SECRETS.values())

    def test_keys_reached_server_memory_over_a_0600_socket_that_is_gone_afterwards(self, live_session: LiveSession) -> None:
        line = next(line for line in live_session.keys_log.splitlines() if line.startswith("KEYS "))
        received = json.loads(line[len("KEYS ") :])
        assert received["names"] == sorted(live_session.plan.required_key_envs)
        assert received["socket_mode"] == "0o600"
        assert received["socket_exists_after"] is False
        for env_name, value in SECRETS.items():
            if env_name in received["sha256"]:
                assert received["sha256"][env_name] == hashlib.sha256(value.encode()).hexdigest()
        assert "SOCKET-READY 0o600" in live_session.keys_log

    def test_agents_started_only_after_the_keys_were_delivered(self, live_session: LiveSession) -> None:
        line = next(line for line in live_session.keys_log.splitlines() if line.startswith("KEYS "))
        received_ns = json.loads(line[len("KEYS ") :])["received_at_ns"]
        for name in live_session.agents.values():
            started = inspect_container(name)["State"]["StartedAt"]
            started_ns = int(datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp() * 1e9)
            assert started_ns >= received_ns - 5_000_000, f"{name} started before the keys were delivered"

    def test_the_sentinel_file_is_gone_after_a_successful_start(self, live_session: LiveSession) -> None:
        nonce = live_session.plan.sentinel_nonce
        assert nonce
        leftovers = [
            p for p in live_session.session_dir.rglob("*") if p.is_file() and nonce in p.read_text(errors="ignore")
        ]
        assert leftovers == []

    def test_problem_file_landed_in_the_shared_folder_on_the_mac(self, live_session: LiveSession) -> None:
        files = [p for p in (live_session.session_dir).rglob("*") if p.is_file() and p.read_bytes() == b"live problem"]
        assert files


@pytest.mark.docker
class TestLiveNetworkIsolation:
    def test_each_agent_is_on_exactly_one_network_and_the_server_is_on_all_of_them(self, live_session: LiveSession) -> None:
        agent_nets: list[str] = []
        for name in live_session.agents.values():
            nets = list(inspect_container(name)["NetworkSettings"]["Networks"])
            assert len(nets) == 1
            agent_nets.extend(nets)
        assert len(set(agent_nets)) == len(live_session.agents)
        server_nets = set(inspect_container(live_session.server)["NetworkSettings"]["Networks"])
        assert set(agent_nets) <= server_nets
        assert len(server_nets) == len(agent_nets) + 1

    def test_internal_flag_matches_the_network_mode(self, live_session: LiveSession) -> None:
        for name in live_session.agents.values():
            (net,) = inspect_container(name)["NetworkSettings"]["Networks"]
            internal = json.loads(docker_cli("network", "inspect", net).stdout)[0]["Internal"]
            assert internal is (live_session.mode == "closed")

    def test_agents_cannot_reach_each_other_by_ip_or_by_name_in_either_mode(self, live_session: LiveSession) -> None:
        agents = list(live_session.agents.values())
        assert len(agents) == 3
        for i, src in enumerate(agents):
            dst = agents[(i + 1) % len(agents)]  # every agent is probed against a peer, in a full cycle
            (info,) = inspect_container(dst)["NetworkSettings"]["Networks"].values()
            assert not tcp_probe(src, info["IPAddress"], 9999, timeout=2), f"{src} reached {dst} by IP"
            assert not dns_resolves(src, dst), f"{src} can resolve {dst}'s name"

    def test_every_agent_reaches_the_server_on_its_own_network(self, live_session: LiveSession) -> None:
        create = next(c for c in live_session.plan.commands if "BOARD_SERVER_URL" in c)
        url = re.search(r"BOARD_SERVER_URL=(http://[\w.-]+:\d+)", create)
        assert url
        host, port = url.group(1)[len("http://") :].rsplit(":", 1)
        for name in live_session.agents.values():
            assert tcp_probe(name, host, int(port)), f"{name} cannot reach the server at {host}:{port}"

    def test_closed_mode_blocks_the_internet_open_mode_allows_it(self, live_session: LiveSession) -> None:
        reachable_from_mac = probe_internet()
        for name in live_session.agents.values():
            can_reach = tcp_probe(name, "1.1.1.1", 443)
            if live_session.mode == "closed":
                assert not can_reach, "a closed-mode agent reached the internet"
            elif reachable_from_mac:
                assert can_reach, "an open-mode agent should have internet access"

    def test_the_server_always_keeps_its_own_egress(self, live_session: LiveSession) -> None:
        if not probe_internet():
            pytest.skip("host has no internet to compare against")
        code = "import socket; s=socket.socket(); s.settimeout(4); s.connect(('1.1.1.1',443)); print('CONNECTED')"
        out = docker_cli("exec", live_session.server, "python3", "-c", code, timeout=40)
        assert "CONNECTED" in out.stdout


@pytest.mark.docker
class TestLiveStopAndCleanup:
    def test_stop_then_delete_through_real_docker_leave_nothing_behind(
        self, docker_ready: None, standin_image: StandIn, tmp_path: Path
    ) -> None:
        session_dir = tmp_path / "space dir" / "sess"
        session_id = f"bhclean{uuid.uuid4().hex[:8]}"
        config = HarnessConfig(server_image=standin_image.image, agent_image=standin_image.image)
        plan = plan_start(
            session_dir=session_dir, session_id=session_id, problem_text="p", env=dict(HOST_ENV), config=config,
            rng=random.Random(3),
        )  # fmt: skip
        planned = planned_resources(plan)
        try:
            failed_at, results = run_plan_for_real(plan, dict(HOST_ENV))
            assert failed_at is None, results[-1].stderr
            seed_session_db(session_dir, session_id, "open", list(planned.models.items()))
            assert all(container_state(c) == "running" for c in planned.containers)

            assert run_plan_for_real(plan_stop(session_dir=session_dir), dict(HOST_ENV))[0] is None
            wait_until_gone(planned.server)
            for agent_container in planned.agents.values():
                assert container_state(agent_container) == "exited", "stop must keep agent containers (and their packages)"
            nets = docker_cli("network", "ls", "--format", "{{.Name}}").stdout.split()
            assert set(planned.networks) <= set(nets), "stop must keep the networks the agents are attached to"

            assert run_plan_for_real(plan_delete(session_dir=session_dir, remove_folder=True), dict(HOST_ENV))[0] is None
            assert [container_state(c) for c in planned.containers] == ["absent"] * len(planned.containers)
            nets_after = docker_cli("network", "ls", "--format", "{{.Name}}").stdout.split()
            assert not set(planned.networks) & set(nets_after)
            assert not session_dir.exists()
        finally:
            force_cleanup(plan)

    def test_resume_starts_the_same_agent_containers_again_without_recreating_them(
        self, docker_ready: None, standin_image: StandIn, tmp_path: Path
    ) -> None:
        session_dir = tmp_path / "space dir" / "sess"
        session_id = f"bhres{uuid.uuid4().hex[:8]}"
        config = HarnessConfig(server_image=standin_image.image, agent_image=standin_image.image)
        plan = plan_start(
            session_dir=session_dir, session_id=session_id, problem_text="p", env=dict(HOST_ENV), config=config,
            rng=random.Random(8),
        )  # fmt: skip
        planned = planned_resources(plan)
        try:
            assert run_plan_for_real(plan, dict(HOST_ENV))[0] is None
            seed_session_db(session_dir, session_id, "open", list(planned.models.items()))
            ids_before = {c: inspect_container(c)["Id"] for c in planned.agents.values()}
            assert run_plan_for_real(plan_stop(session_dir=session_dir), dict(HOST_ENV))[0] is None
            wait_until_gone(planned.server)

            resume = plan_resume(session_dir=session_dir, env=dict(HOST_ENV), live_server_containers=(), config=config)
            failed_at, results = run_plan_for_real(resume, dict(HOST_ENV))
            assert failed_at is None, results[-1].stderr
            assert all(container_state(c) == "running" for c in planned.containers)
            assert {c: inspect_container(c)["Id"] for c in planned.agents.values()} == ids_before
            assert "KEYS " in wait_for_log(planned.server, "KEYS "), "a resumed server must receive the keys again"
        finally:
            with contextlib.suppress(Exception):
                run_plan_for_real(plan_stop(session_dir=session_dir), dict(HOST_ENV))
            force_cleanup(plan)


@pytest.mark.docker
class TestLiveMountPreflight:
    def test_an_empty_server_mount_is_caught_before_any_agent_starts(
        self, docker_ready: None, standin_image: StandIn, tmp_path: Path
    ) -> None:
        session_dir = tmp_path / "space dir" / "sess"
        wrong_dir = tmp_path / "unshared empty dir"
        wrong_dir.mkdir()
        session_id = f"bhmnt{uuid.uuid4().hex[:8]}"
        config = HarnessConfig(server_image=standin_image.image, agent_image=standin_image.image)
        plan = plan_start(
            session_dir=session_dir, session_id=session_id, problem_text="p", env=dict(HOST_ENV), config=config,
            rng=random.Random(4),
        )  # fmt: skip
        planned = planned_resources(plan)

        def sabotage(_index: int, command: str) -> str:
            tokens = shlex.split(command)
            if tokens[:2] == ["docker", "run"] and not {"|", "||", "&&", ";"} & set(tokens):
                return shlex.join(t.replace(str(session_dir), str(wrong_dir)) for t in tokens)
            return command

        try:
            failed_at, results = run_plan_for_real(plan, dict(HOST_ENV), tamper=sabotage)
            assert failed_at is not None, "a server that cannot see the sentinel must stop the start"
            assert re.search(r"mount|file sharing|shared paths|sentinel", results[-1].stderr, re.I), results[-1].stderr
            assert container_state(planned.server) == "running", "the server was up; only its mount was wrong"
            assert "KEYS " not in container_logs(planned.server), "keys must not be sent through an unverified mount"
            states = {c: container_state(c) for c in planned.agents.values()}
            assert set(states.values()) == {"created"}, f"an agent was started before the mount was verified: {states}"
            cleanup = run_plan_for_real(plan_delete(session_dir=session_dir, remove_folder=True), dict(HOST_ENV))
            assert cleanup[0] is None, cleanup[1][-1].stderr
            assert [container_state(c) for c in planned.containers] == ["absent"] * len(planned.containers)
        finally:
            force_cleanup(plan)


SQLITE_PROGRAM = textwrap.dedent(
    """\
    import sys
    from pathlib import Path
    from board_harness.core.db import Database

    phase = sys.argv[1]
    db = Database(Path("/work/state.db"), schema_path=Path("/app/contracts/schema.sql"))
    if phase == "write":
        db.init_schema()
        values = db.pragma_values()
        assert values["journal_mode"] == "delete", values
        assert values["locking_mode"] == "exclusive", values
        with db.transaction():
            db.execute("INSERT INTO posts (author, body, created_at) VALUES ('user', 'from the container', 'now')")
        print("WROTE", values)
    else:
        rows = [tuple(r) for r in db.query_all("SELECT id, author, body FROM posts ORDER BY id")]
        assert db.query_one("PRAGMA integrity_check")[0] == "ok"
        print("READ", rows)
    db.close()
    """
)


@pytest.mark.docker
class TestLiveSqliteOnBindMounts:
    @pytest.fixture(params=["tmp-space-dir", "repo-volume-space-dir"])
    def session_folder(self, request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Path]:
        if request.param == "tmp-space-dir":
            folder = tmp_path / "space dir"
            folder.mkdir()
            yield folder
            return
        scratch = SCRATCH_PARENT / f".scratch-{uuid.uuid4().hex[:8]}"
        folder = scratch / "space dir"
        folder.mkdir(parents=True)
        try:
            yield folder
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def run_program(self, folder: Path, phase: str) -> subprocess.CompletedProcess[str]:
        program = folder.parent / "program.py"
        program.write_text(SQLITE_PROGRAM)
        return docker_cli(
            "run", "--rm", "--pull=never",
            "-v", f"{folder}:/work",
            "-v", f"{program}:/program.py:ro",
            "-v", f"{REPO_ROOT / 'src'}:/app/src:ro",
            "-v", f"{REPO_ROOT / 'contracts'}:/app/contracts:ro",
            "-e", "PYTHONPATH=/app/src",
            BASE_IMAGE, "python3", "/program.py", phase,
        )  # fmt: skip

    def test_delete_journal_and_exclusive_locking_work_across_a_mount_and_a_reopen(
        self, docker_ready: None, session_folder: Path
    ) -> None:
        wrote = self.run_program(session_folder, "write")
        assert wrote.returncode == 0, wrote.stderr
        assert "WROTE" in wrote.stdout
        reopened = self.run_program(session_folder, "read")
        assert reopened.returncode == 0, reopened.stderr
        assert "from the container" in reopened.stdout

    def test_no_wal_or_shm_files_are_ever_created_on_the_mount(self, docker_ready: None, session_folder: Path) -> None:
        assert self.run_program(session_folder, "write").returncode == 0
        leftovers = sorted(p.name for p in session_folder.iterdir())
        assert leftovers == ["state.db"], leftovers

    def test_the_mac_can_open_what_the_container_wrote_and_the_container_can_open_what_the_mac_wrote(
        self, docker_ready: None, session_folder: Path
    ) -> None:
        assert self.run_program(session_folder, "write").returncode == 0
        host_db = Database(session_folder / "state.db")
        assert [tuple(r) for r in host_db.query_all("SELECT author, body FROM posts")] == [("user", "from the container")]
        with host_db.transaction():
            host_db.execute("INSERT INTO posts (author, body, created_at) VALUES ('heron', 'from the mac', 'now')")
        host_db.close()
        reread = self.run_program(session_folder, "read")
        assert reread.returncode == 0, reread.stderr
        assert "from the mac" in reread.stdout and "from the container" in reread.stdout

    def test_the_folder_name_with_spaces_and_a_quote_works_as_a_bind_source(self, docker_ready: None, tmp_path: Path) -> None:
        folder = tmp_path / "External SSD" / AWKWARD_NAME
        folder.mkdir(parents=True)
        out = docker_cli("run", "--rm", "--pull=never", "-v", f"{folder}:/work", BASE_IMAGE, "sh", "-c", "echo hi > /work/proof")
        assert out.returncode == 0, out.stderr
        assert (folder / "proof").read_text().strip() == "hi"
