"""Agent container runtime: Freehand wrapper, prompt patcher, status line, snapshotter, CLI, and supervisor."""
from __future__ import annotations

from board_harness.agent.prompt import build_agent_prompt
from board_harness.agent.snapshot import diff_snapshots, scan_shared_tree
from board_harness.agent.status_line import combine_status_line, format_board_segment
from board_harness.agent.wrapper import (
    BoardAgent,
    build_freehand_config,
    run_wrapper,
    write_freehand_session,
)

__all__ = [
    "BoardAgent",
    "build_agent_prompt",
    "build_freehand_config",
    "combine_status_line",
    "diff_snapshots",
    "format_board_segment",
    "run_wrapper",
    "scan_shared_tree",
    "write_freehand_session",
]
