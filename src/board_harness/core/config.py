"""Harness configuration model and loader."""
from __future__ import annotations

import math
import os
import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

DEFAULT_IGNORED_DIRS: tuple[str, ...] = (
    ".git",
    "node_modules",
    ".venv",
    "__pycache__",
    "target",
    "dist",
    "build",
)


class HarnessConfig(BaseModel):
    sessions_base_dir: Path = Field(default_factory=Path.home)
    spend_alert_step_usd: float = Field(default=5.0, gt=0)
    max_shared_file_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    ignored_dirs: tuple[str, ...] = DEFAULT_IGNORED_DIRS
    memory_limit: str = "4g"
    cpus: str = "2"
    pids_limit: int = Field(default=512, ge=32)
    sse_stdout_ring_bytes: int = Field(default=16 * 1024, ge=1024)
    heartbeat_timeout_s: float = Field(default=45.0, gt=0)
    sleep_jump_grace_s: float = Field(default=15.0, gt=0)
    shared_poll_interval_s: float = Field(default=2.0, gt=0)
    server_port: int = Field(default=0, ge=0, le=65535)
    server_image: str = "board-harness-server:latest"
    agent_image: str = "board-harness-agent:latest"

    @field_validator("cpus", mode="before")
    @classmethod
    def _coerce_cpus(cls, value: Any) -> str:
        if isinstance(value, bool):
            raise ValueError("cpus must be a positive number or numeric string, not bool")
        if isinstance(value, (int, float)):
            num = float(value)
            if not math.isfinite(num) or num <= 0:
                raise ValueError("cpus must be a finite positive number")
            return str(value)
        if isinstance(value, str):
            text = value.strip()
            try:
                num = float(text)
            except ValueError as exc:
                raise ValueError(f"cpus must be a positive number, got {value!r}") from exc
            if not math.isfinite(num) or num <= 0:
                raise ValueError(f"cpus must be a finite positive number, got {value!r}")
            return text
        raise ValueError(f"cpus must be a positive number or numeric string, got {type(value).__name__}")


def default_config_path() -> Path:
    env_path = os.environ.get("BOARD_HARNESS_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".config" / "board-harness" / "config.toml"


def load_config(path: Path | None = None) -> HarnessConfig:
    target = path or default_config_path()
    if not target.is_file():
        return HarnessConfig()
    raw = tomllib.loads(target.read_text(encoding="utf-8"))
    if "sessions_base_dir" in raw and isinstance(raw["sessions_base_dir"], str):
        raw["sessions_base_dir"] = Path(raw["sessions_base_dir"]).expanduser()
    if "ignored_dirs" in raw and isinstance(raw["ignored_dirs"], list):
        raw["ignored_dirs"] = tuple(str(x) for x in raw["ignored_dirs"])
    return HarnessConfig(**raw)
