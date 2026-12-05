"""End-to-end launcher tests for browser open/banner, failed-start/resume rollback, and config defaults.

Covers:
- `start` and `resume` print session location/URL and open the browser by default (with `--no-open`,
  `open_browser=False`, and `BOARD_HARNESS_NO_OPEN=1` as opt-outs).
- Failed `start` (and `resume`) rolls back created containers & networks cleanly.
- `BOARD_PUBLIC_PORT` passed to server container on `start` and `resume`.
- `sessions_base_dir` defaults to home folder `Path.home()`.
- Numeric `cpus = 2` / `cpus = 1.5` in `config.toml` works cleanly.
- Helper persists resolved server config TOML and retargets host directories safely.
"""
from __future__ import annotations

import json
import random
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from board_harness.core.config import HarnessConfig, load_config
from board_harness.launcher.helper import (
    main as helper_main,
)
from board_harness.launcher.helper import (
    plan_delete,
    plan_restart,
    plan_resume,
    plan_start,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BIN_LAUNCHER = REPO_ROOT / "bin" / "board-harness"
SRC_DIR = REPO_ROOT / "src"

HOST_ENV = {
    "ANTHROPIC_API_KEY": "sk-ant-test-key",
    "GEMINI_API_KEY": "AIza-test-key",
    "OPENROUTER_API_KEY": "sk-or-test-key",
}


# =============================================================================
# Config defaults & numeric cpus
# =============================================================================


class TestConfigDefaultsAndNumericCpus:
    def test_default_sessions_base_dir_is_home_folder(self, tmp_path: Path) -> None:
        assert HarnessConfig().sessions_base_dir == Path.home()
        cfg = load_config(tmp_path / "nonexistent.toml")
        assert cfg.sessions_base_dir == Path.home()

        plan = plan_start(
            session_dir=None,
            session_id="bhhome01",
            problem_text="check home default",
            env=dict(HOST_ENV),
            rng=random.Random(1),
        )
        assert plan.session_dir == str(Path.home() / "bhhome01")

    @pytest.mark.parametrize(("toml_val", "expected"), [("2", "2"), ("1.5", "1.5"), ('"3"', "3"), ('" 2.5 "', "2.5")])
    def test_numeric_and_string_cpus_in_toml_config(self, tmp_path: Path, toml_val: str, expected: str) -> None:
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(f"cpus = {toml_val}\n", encoding="utf-8")
        cfg = load_config(cfg_file)
        assert cfg.cpus == expected

        plan = plan_start(
            session_dir=tmp_path / "sess",
            session_id="bhcpu01",
            problem_text="check cpus",
            env=dict(HOST_ENV),
            config=cfg,
            rng=random.Random(2),
        )
        creates = [c for c in plan.commands if "docker create" in c]
        assert creates
        for cmd in creates:
            tokens = shlex.split(cmd)
            idx = tokens.index("--cpus")
            assert tokens[idx + 1] == expected

    @pytest.mark.parametrize("bad_val", [True, False, 0, -2, float("inf"), "0", "-1.5", "fast"])
    def test_invalid_cpus_values_are_rejected(self, bad_val: Any) -> None:
        with pytest.raises(ValidationError):
            HarnessConfig(cpus=bad_val)


# =============================================================================
# Launcher open-browser, banner, rollback, and host-dir retargeting
# =============================================================================


LAUNCHER_FAKE_DOCKER_PY = r'''
import json, os, subprocess, sys
from pathlib import Path

tool = sys.argv[1]
argv = sys.argv[2:]
cfg = json.loads(Path(os.environ["FAKE_DOCKER_CFG"]).read_text(encoding="utf-8"))
state_path = Path(cfg["state"])
log_path = Path(cfg["log"])


def load_state():
    if state_path.exists():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {"containers": {}, "networks": {}, "open_calls": [], "open_exec_attempts": 0}


def save_state(st):
    state_path.write_text(json.dumps(st), encoding="utf-8")


def log_call(entry):
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


st = load_state()
log_call({"tool": tool, "argv": argv})

if tool == "open":
    st["open_calls"].append(argv)
    save_state(st)
    sys.exit(int(cfg.get("open_rc", 0)))

if not argv:
    sys.exit(0)

sub = argv[0]


def parse_flags(args, value_flags):
    flags, pos, i = {}, [], 0
    while i < len(args):
        a = args[i]
        if pos:
            pos.append(a)
            i += 1
            continue
        if a.startswith("--") and "=" in a:
            k, v = a.split("=", 1)
            flags.setdefault(k, []).append(v)
            i += 1
        elif a in value_flags:
            flags.setdefault(a, []).append(args[i + 1])
            i += 2
        elif a.startswith("-"):
            flags.setdefault(a, []).append(True)
            i += 1
        else:
            pos.append(a)
            i += 1
    return flags, pos


def match_labels(item_labels, filters):
    for flt in filters:
        if flt.startswith("label="):
            kv = flt[len("label="):]
            if "=" in kv:
                k, v = kv.split("=", 1)
                if item_labels.get(k) != v:
                    return False
            elif kv not in item_labels:
                return False
    return True


if sub == "ps":
    flags, _ = parse_flags(argv[1:], {"--filter", "--format"})
    show_all = "-a" in flags or "--all" in flags
    filters = flags.get("--filter", [])
    for name, info in list(st["containers"].items()):
        if not show_all and not info["running"]:
            continue
        if match_labels(info["labels"], filters):
            print(name)
    sys.exit(0)

if sub == "network":
    act = argv[1] if len(argv) > 1 else ""
    rest = argv[2:]
    if act == "create":
        flags, pos = parse_flags(rest, {"--label"})
        name = pos[-1]
        labels = dict(x.partition("=")[::2] for x in flags.get("--label", []))
        st["networks"][name] = {"labels": labels, "internal": "--internal" in flags}
        save_state(st)
        print(name)
        sys.exit(0)
    if act == "connect":
        sys.exit(0)
    if act == "ls":
        flags, _ = parse_flags(rest, {"--filter", "--format"})
        filters = flags.get("--filter", [])
        for name, info in list(st["networks"].items()):
            if match_labels(info["labels"], filters):
                print(name)
        sys.exit(0)
    if act == "rm":
        for name in rest:
            st["networks"].pop(name, None)
        save_state(st)
        sys.exit(0)
    sys.exit(0)

if sub == "run":
    flags, pos = parse_flags(
        argv[1:],
        {"--entrypoint", "-e", "-v", "--name", "--network", "--label", "-p", "--memory", "--cpus", "--pids-limit", "--restart"},
    )
    if flags.get("--entrypoint") == ["board-harness-helper"]:
        helper_env = dict(os.environ)
        helper_env["PYTHONPATH"] = cfg["src_dir"]
        # Map /work-session and /etc/board-harness/config.toml bind mounts back to host paths.
        mounts = {}
        for v in flags.get("-v", []):
            parts = v.split(":")
            if len(parts) >= 2:
                mounts[parts[1]] = parts[0]
        for e in flags.get("-e", []):
            if "=" in e:
                k, v = e.split("=", 1)
                helper_env[k] = mounts.get(v, v)
        helper_args = [mounts.get(a, a) for a in pos[1:]]
        proc = subprocess.run(
            [sys.executable, "-m", "board_harness.launcher.helper", *helper_args],
            env=helper_env,
        )
        sys.exit(proc.returncode)

    name = (flags.get("--name") or [""])[0]
    if cfg.get("fail_on") == "run":
        print("simulated docker run failure", file=sys.stderr)
        sys.exit(1)
    labels = dict(x.partition("=")[::2] for x in flags.get("--label", []))
    mounts = []
    for v in flags.get("-v", []):
        parts = v.split(":")
        mounts.append((parts[0], parts[1]))
    st["containers"][name] = {"running": True, "labels": labels, "mounts": mounts, "rm": "--rm" in flags}
    save_state(st)
    print(name)
    sys.exit(0)

if sub == "create":
    flags, _ = parse_flags(
        argv[1:],
        {"--name", "--restart", "--memory", "--cpus", "--pids-limit", "--network", "--label", "-v", "-e"},
    )
    name = (flags.get("--name") or [""])[0]
    created_agents = [n for n, info in st["containers"].items() if info["labels"].get("board-harness.role") == "agent"]
    if cfg.get("fail_on") == "create_second" and len(created_agents) >= 1:
        print("simulated second agent create failure", file=sys.stderr)
        sys.exit(1)
    labels = dict(x.partition("=")[::2] for x in flags.get("--label", []))
    st["containers"][name] = {"running": False, "labels": labels, "mounts": [], "rm": False}
    save_state(st)
    print(name)
    sys.exit(0)

if sub == "start":
    name = argv[-1]
    if cfg.get("fail_on") == "start":
        print("simulated docker start failure", file=sys.stderr)
        sys.exit(1)
    if name not in st["containers"]:
        print(f"No such container: {name}", file=sys.stderr)
        sys.exit(1)
    st["containers"][name]["running"] = True
    save_state(st)
    print(name)
    sys.exit(0)

if sub == "stop":
    name = argv[-1]
    c = st["containers"].get(name)
    if c is None:
        sys.exit(1)
    if c.get("rm"):
        st["containers"].pop(name, None)
    else:
        c["running"] = False
    save_state(st)
    sys.exit(0)

if sub == "rm":
    for arg in argv[1:]:
        if not arg.startswith("-"):
            st["containers"].pop(arg, None)
    save_state(st)
    sys.exit(0)

if sub == "port":
    hp = cfg.get("host_port", "54321")
    if hp:
        print(f"127.0.0.1:{hp}")
    sys.exit(0)

if sub == "exec":
    flags, pos = parse_flags(argv[1:], set())
    ctr, cmd = pos[0], pos[1:]
    if "-i" in flags:
        _ = sys.stdin.read()
        if cfg.get("fail_on") == "handoff":
            print("simulated key handoff failure", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
    if cmd[:2] == ["cat", ] or (cmd and cmd[0] == "cat"):
        if cfg.get("mount_mode") == "empty":
            sys.exit(1)
        c = st["containers"].get(ctr, {})
        target = cmd[1]
        for src, dst in c.get("mounts", []):
            if target.startswith(dst + "/"):
                real = Path(src) / target[len(dst) + 1:]
                if real.is_file():
                    sys.stdout.write(real.read_text(encoding="utf-8"))
                    sys.exit(0)
        sys.exit(1)
    if cmd[:2] == ["board-harness-cli", "open"]:
        st["open_exec_attempts"] += 1
        fail_first = int(cfg.get("open_exec_fail_first", 0))
        save_state(st)
        if st["open_exec_attempts"] <= fail_first:
            sys.exit(1)
        print("http://localhost:8080/#bootnonce123")
        sys.exit(0)
    sys.exit(0)

sys.exit(0)
'''


class LauncherHarness:
    """Runs the real POSIX `bin/board-harness` against a fake Docker shim backed by the real Python helper."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir(parents=True)
        self.home = root / "home"
        self.home.mkdir()
        shim = root / "fake_docker.py"
        shim.write_text(LAUNCHER_FAKE_DOCKER_PY, encoding="utf-8")
        for tool in ("docker", "open"):
            p = self.bin / tool
            p.write_text(
                f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(shim))} {tool} \"$@\"\n",
                encoding="utf-8",
            )
            p.chmod(0o755)
        (self.bin / "sleep").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.bin / "sleep").chmod(0o755)
        self.state_path = root / "state.json"
        self.log_path = root / "calls.jsonl"
        self.cfg_path = root / "cfg.json"
        self.cfg: dict[str, Any] = {
            "state": str(self.state_path),
            "log": str(self.log_path),
            "src_dir": str(SRC_DIR),
            "mount_mode": "ok",
            "host_port": "54321",
        }
        self._flush()

    def _flush(self) -> None:
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")

    def configure(self, **kwargs: Any) -> None:
        self.cfg.update(kwargs)
        self._flush()

    @property
    def state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {"containers": {}, "networks": {}, "open_calls": [], "open_exec_attempts": 0}
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def run(self, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(self.home),
            "FAKE_DOCKER_CFG": str(self.cfg_path),
            **HOST_ENV,
            **(extra_env or {}),
        }
        return subprocess.run(
            [str(BIN_LAUNCHER), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )


@pytest.fixture
def launcher(tmp_path: Path) -> LauncherHarness:
    return LauncherHarness(tmp_path / "lh")


class TestLauncherOpenAndRollback:
    def test_plan_start_and_plan_resume_open_browser_by_default(self, tmp_path: Path) -> None:
        sdir = tmp_path / "default-open"
        p_start = plan_start(
            session_dir=sdir,
            session_id="bhdefopen",
            problem_text="hi",
            env=dict(HOST_ENV),
        )
        assert any("board-harness-cli open" in cmd for cmd in p_start.commands)
        assert any("open \"$_bh_url\"" in cmd for cmd in p_start.commands)

        p_start_no = plan_start(
            session_dir=sdir,
            session_id="bhdefopen",
            problem_text="hi",
            env=dict(HOST_ENV),
            open_browser=False,
        )
        assert not any("board-harness-cli open" in cmd for cmd in p_start_no.commands)

        sdir.mkdir(parents=True)
        (sdir / ".launcher.json").write_text(
            json.dumps(
                {
                    "session_id": "bhdefopen",
                    "network_mode": "open",
                    "agents": [
                        {"name": "heron", "model_alias": "opus", "reasoning_effort": "high", "key_env": "ANTHROPIC_API_KEY"}
                    ],
                }
            ),
            encoding="utf-8",
        )
        p_resume = plan_resume(session_dir=sdir, env=dict(HOST_ENV))
        assert any("board-harness-cli open" in cmd for cmd in p_resume.commands)

        p_resume_no = plan_resume(session_dir=sdir, env=dict(HOST_ENV), open_browser=False)
        assert not any("board-harness-cli open" in cmd for cmd in p_resume_no.commands)

    def test_start_prints_session_location_and_opens_browser(self, launcher: LauncherHarness, tmp_path: Path) -> None:
        sdir = tmp_path / "my session"
        launcher.configure(open_exec_fail_first=2, host_port="41234")
        proc = launcher.run("start", "--session-dir", str(sdir), "--session-id", "bhopen1", "--problem", "hello")
        assert proc.returncode == 0, proc.stderr
        assert "Session: bhopen1" in proc.stdout
        assert f"Folder: {sdir}" in proc.stdout
        assert "URL: http://localhost:41234/#bootnonce123" in proc.stdout
        assert launcher.state["open_calls"] == [["http://localhost:41234/#bootnonce123"]]
        assert launcher.state["open_exec_attempts"] == 3

    def test_start_respects_no_open_flag_and_env(self, launcher: LauncherHarness, tmp_path: Path) -> None:
        sdir = tmp_path / "sess-no-open"
        proc = launcher.run(
            "start", "--session-dir", str(sdir), "--session-id", "bhnoopen", "--problem", "hi", "--no-open"
        )
        assert proc.returncode == 0, proc.stderr
        assert "Session: bhnoopen" in proc.stdout
        assert f"Folder: {sdir}" in proc.stdout
        assert launcher.state["open_calls"] == []

        # Stop and resume with BOARD_HARNESS_NO_OPEN=1 -> prints URL, does NOT call `open`
        stop_proc = launcher.run("stop", str(sdir))
        assert stop_proc.returncode == 0, stop_proc.stderr
        res = launcher.run("resume", str(sdir), extra_env={"BOARD_HARNESS_NO_OPEN": "1"})
        assert res.returncode == 0, res.stderr
        assert "Session: bhnoopen" in res.stdout
        assert f"Folder: {sdir}" in res.stdout
        assert "URL: http://localhost:54321/#bootnonce123" in res.stdout
        assert launcher.state["open_calls"] == []

    def test_resume_opens_browser_by_default(self, launcher: LauncherHarness, tmp_path: Path) -> None:
        sdir = tmp_path / "sess-resume-open"
        assert (
            launcher.run("start", "--session-dir", str(sdir), "--session-id", "bhresopen", "--problem", "hi", "--no-open").returncode
            == 0
        )
        assert launcher.run("stop", str(sdir)).returncode == 0
        res = launcher.run("resume", str(sdir))
        assert res.returncode == 0, res.stderr
        assert "Session: bhresopen" in res.stdout
        assert f"Folder: {sdir}" in res.stdout
        assert "URL: http://localhost:54321/#bootnonce123" in res.stdout
        assert launcher.state["open_calls"] == [["http://localhost:54321/#bootnonce123"]]

    def test_headless_open_failure_does_not_rollback_healthy_start(
        self, launcher: LauncherHarness, tmp_path: Path
    ) -> None:
        sdir = tmp_path / "sess-headless"
        launcher.configure(open_rc=1)
        proc = launcher.run("start", "--session-dir", str(sdir), "--session-id", "bhhead1", "--problem", "hi")
        assert proc.returncode == 0, proc.stderr
        assert "URL: http://localhost:54321/#bootnonce123" in proc.stdout
        assert launcher.state["containers"], "containers must remain running if only `open` fails"

    def test_failed_start_on_mount_preflight_rolls_back_all_containers_and_networks(
        self, launcher: LauncherHarness, tmp_path: Path
    ) -> None:
        sdir = tmp_path / "sess-bad-mount"
        launcher.configure(mount_mode="empty")
        proc = launcher.run("start", "--session-dir", str(sdir), "--session-id", "bhfailmnt", "--problem", "hi")
        assert proc.returncode == 2
        assert "mount preflight failed" in proc.stderr.lower()
        assert launcher.state["containers"] == {}
        assert launcher.state["networks"] == {}
        assert not list(sdir.glob(".bh-sentinel-*"))

    def test_failed_start_on_key_handoff_rolls_back_all_containers_and_networks(
        self, launcher: LauncherHarness, tmp_path: Path
    ) -> None:
        sdir = tmp_path / "sess-bad-keys"
        launcher.configure(fail_on="handoff")
        proc = launcher.run("start", "--session-dir", str(sdir), "--session-id", "bhfailkey", "--problem", "hi")
        assert proc.returncode != 0
        assert launcher.state["containers"] == {}
        assert launcher.state["networks"] == {}

    def test_failed_start_on_second_agent_create_rolls_back_first_agent_and_networks(
        self, launcher: LauncherHarness, tmp_path: Path
    ) -> None:
        sdir = tmp_path / "sess-bad-create"
        launcher.configure(fail_on="create_second")
        proc = launcher.run("start", "--session-dir", str(sdir), "--session-id", "bhfailcr", "--problem", "hi")
        assert proc.returncode != 0
        assert launcher.state["containers"] == {}
        assert launcher.state["networks"] == {}

    def test_failed_start_on_agent_start_rolls_back_everything(
        self, launcher: LauncherHarness, tmp_path: Path
    ) -> None:
        sdir = tmp_path / "sess-bad-start"
        launcher.configure(fail_on="start")
        proc = launcher.run("start", "--session-dir", str(sdir), "--session-id", "bhfailst", "--problem", "hi")
        assert proc.returncode != 0
        assert launcher.state["containers"] == {}
        assert launcher.state["networks"] == {}

    def test_failed_resume_rolls_back_only_server_and_preserves_agent_containers(
        self, launcher: LauncherHarness, tmp_path: Path
    ) -> None:
        sdir = tmp_path / "sess-fail-resume"
        assert (
            launcher.run("start", "--session-dir", str(sdir), "--session-id", "bhresfail", "--problem", "hi", "--no-open").returncode
            == 0
        )
        assert launcher.run("stop", str(sdir)).returncode == 0
        agents_before = set(launcher.state["containers"].keys())
        nets_before = set(launcher.state["networks"].keys())
        assert len(agents_before) == 2

        launcher.configure(mount_mode="empty")
        res = launcher.run("resume", str(sdir))
        assert res.returncode == 2
        assert set(launcher.state["containers"].keys()) == agents_before
        assert set(launcher.state["networks"].keys()) == nets_before
        assert not list(sdir.glob(".bh-sentinel-*"))

    def test_board_public_port_env_passed_to_server_container(self, tmp_path: Path) -> None:
        p_default = plan_start(
            session_dir=tmp_path / "s1",
            session_id="bhport1",
            problem_text="hi",
            env=dict(HOST_ENV),
        )
        run_default = next(c for c in p_default.commands if c.startswith("docker run "))
        assert "BOARD_PUBLIC_PORT=0" in shlex.split(run_default)

        cfg = HarnessConfig(server_port=9123)
        p_fixed = plan_start(
            session_dir=tmp_path / "s2",
            session_id="bhport2",
            problem_text="hi",
            env=dict(HOST_ENV),
            config=cfg,
        )
        run_fixed = next(c for c in p_fixed.commands if c.startswith("docker run "))
        assert "BOARD_PUBLIC_PORT=9123" in shlex.split(run_fixed)

        # Verify resume also passes BOARD_PUBLIC_PORT
        sdir = tmp_path / "s2"
        sdir.mkdir(parents=True)
        (sdir / ".launcher.json").write_text(
            json.dumps(
                {
                    "session_id": "bhport2",
                    "network_mode": "open",
                    "agents": [
                        {"name": "heron", "model_alias": "opus", "reasoning_effort": "high", "key_env": "ANTHROPIC_API_KEY"}
                    ],
                }
            ),
            encoding="utf-8",
        )
        p_res = plan_resume(session_dir=sdir, env=dict(HOST_ENV), config=cfg)
        run_res = next(c for c in p_res.commands if c.startswith("docker run "))
        assert "BOARD_PUBLIC_PORT=9123" in shlex.split(run_res)

    def test_helper_cli_emits_meta_headers_and_open_by_default(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = helper_main(
            [
                "--meta-header",
                "start",
                "--session-dir",
                str(tmp_path / "s"),
                "--session-id",
                "bhmeta1",
                "--problem",
                "hello",
                "--present-key-env",
                "ANTHROPIC_API_KEY",
                "--present-key-env",
                "GEMINI_API_KEY",
            ]
        )
        assert rc == 0
        lines = capsys.readouterr().out.splitlines()
        assert lines[0] == "#BH_META_SID bhmeta1"
        assert lines[1] == f"#BH_META_DIR {tmp_path / 's'}"
        assert any("board-harness-cli open" in line for line in lines)

    def test_helper_persists_server_config_and_retargets_host_dir_safely(self, tmp_path: Path) -> None:
        cfg = HarnessConfig(spend_alert_step_usd=12.5, heartbeat_timeout_s=90.0)
        plan = plan_start(
            session_dir=tmp_path / "sess",
            session_id="cfgtest",
            models=["gemini@low", "gpt-6.1@low"],
            problem_text="hello",
            env={"GEMINI_API_KEY": "k", "OPENROUTER_API_KEY": "k2"},
            config=cfg,
        )
        joined = "\n".join(plan.commands)
        assert ".harness-config.toml" in joined
        assert "BOARD_HARNESS_CONFIG=/session/.harness-config.toml" in joined
        assert "spend_alert_step_usd = 12.5" in joined

        # Seed manifest in /work-session-like dir, retarget to host dir ALSO containing '/work-session' and quotes
        src_dir = tmp_path / "work-session"
        src_dir.mkdir()
        (src_dir / ".launcher.json").write_text(
            '{"session_id":"cfgtest","network_mode":"open","agents":[{"name":"heron","model_alias":"gemini","reasoning_effort":"low","key_env":"GEMINI_API_KEY"}]}',
            encoding="utf-8",
        )
        tricky_host = "/Users/alice/work-session/bob's run"
        r_plan = plan_resume(
            session_dir=src_dir,
            host_session_dir=tricky_host,
            env={"GEMINI_API_KEY": "k"},
            config=cfg,
        )
        assert r_plan.session_dir == tricky_host
        assert all(str(src_dir) not in cmd for cmd in r_plan.commands)

        d_plan = plan_delete(session_dir=src_dir, host_session_dir=tricky_host, remove_folder=True)
        assert d_plan.session_dir == tricky_host
        assert any("rm -rf" in cmd and "bob" in cmd for cmd in d_plan.commands)

        rst_plan = plan_restart(session_dir=src_dir, agent_name="heron")
        assert any("--container-started" in cmd and "|| true" not in cmd for cmd in rst_plan.commands)
