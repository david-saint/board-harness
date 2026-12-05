"""Canonical Pydantic v2 domain, REST API, SSE, proxy-gate, and launcher models."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from board_harness.core.catalog import FreehandProvider, ProviderRoute

NetworkMode = Literal["open", "closed"]
SessionStatus = Literal["active", "quiet", "stalled", "paused", "failed"]
AgentState = Literal["idle", "wake_in_flight", "working", "paused", "failed"]
PublicAgentState = Literal["idle", "working", "paused", "failed"]
DMDirection = Literal["user_to_agent", "agent_to_user"]
SharedEventType = Literal["created", "modified", "deleted", "renamed"]
StepKind = Literal["command", "assistant", "notice", "error"]
NotificationKind = Literal[
    "mention_user",
    "dm_reply",
    "session_quiet",
    "session_stalled",
    "spend_milestone",
]


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class PostView(BaseModel):
    id: int
    author: str
    body: str
    mentions: list[str] = Field(default_factory=list)
    woke_agents: list[str] = Field(default_factory=list)
    notified_user: bool = False
    referenced_files: list[str] = Field(default_factory=list)
    created_at: str


class UnreadSummary(BaseModel):
    count: int
    authors: list[str] = Field(default_factory=list)
    mentions_you_count: int = 0
    latest_post_id: int = 0


class DirectMessageView(BaseModel):
    id: int
    agent_name: str
    direction: DMDirection
    body: str
    delivered: bool
    turn_number: int | None = None
    created_at: str


class AgentStepView(BaseModel):
    id: int
    agent_name: str
    turn_number: int
    step_kind: StepKind
    cmd_id: str | None = None
    description: str = ""
    command: str = ""
    exit_code: int | None = None
    output_preview: str = ""
    output_truncated: bool = False
    linked_post_id: int | None = None
    linked_file_path: str | None = None
    linked_file_version: int | None = None
    started_at: str
    ended_at: str | None = None


class SpendTotals(BaseModel):
    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float = 0.0
    cost_known: bool = True


class AgentView(BaseModel):
    name: str
    model_alias: str
    display_name: str
    provider_route: ProviderRoute
    freehand_provider: FreehandProvider
    model_id: str
    reasoning_effort: str
    state: PublicAgentState
    internal_state: AgentState
    container_alive: bool = True
    turn_number: int = 0
    turn_started_at: str | None = None
    current_activity_desc: str | None = None
    current_activity_cmd: str | None = None
    current_activity_started_at: str | None = None
    last_failure_reason: str | None = None
    last_failed_at: str | None = None
    last_restarted_at: str | None = None
    spend: SpendTotals = Field(default_factory=SpendTotals)
    recent_steps: list[AgentStepView] = Field(default_factory=list)
    direct_messages: list[DirectMessageView] = Field(default_factory=list)


class SharedVersionView(BaseModel):
    seq: int
    path: str
    version_num: int
    event_type: SharedEventType
    old_path: str | None = None
    blob_sha256: str | None = None
    size_bytes: int = 0
    is_symlink: bool = False
    symlink_target: str | None = None
    author: str | None = None
    ambiguous: bool = False
    summary: str = ""
    created_at: str


class SharedFileView(BaseModel):
    path: str
    version_count: int
    latest_version: int
    size_bytes: int = 0
    is_symlink: bool = False
    symlink_target: str | None = None
    deleted: bool = False
    last_author: str | None = None
    last_ambiguous: bool = False
    last_updated_at: str


class SharedFileContentView(BaseModel):
    path: str
    version_num: int
    is_symlink: bool = False
    symlink_target: str | None = None
    deleted: bool = False
    is_binary: bool = False
    content: str | None = None
    size_bytes: int = 0
    author: str | None = None
    ambiguous: bool = False
    created_at: str


class SharedDiffHunk(BaseModel):
    kind: Literal["unchanged", "added", "removed", "changed"]
    heading: str = ""
    text: str
    line_count: int = 0


class SharedDiffView(BaseModel):
    path: str
    from_version: int
    to_version: int
    summary: str
    author: str | None = None
    ambiguous: bool = False
    unified_diff: str
    hunks: list[SharedDiffHunk] = Field(default_factory=list)


class SessionHeaderView(BaseModel):
    session_id: str
    title: str
    network_mode: NetworkMode
    status: SessionStatus
    spend_usd: float = 0.0
    spend_alert_step_usd: float = 5.0
    host_shared_path: str = ""
    created_at: str
    updated_at: str


class SessionSnapshot(BaseModel):
    last_event_id: int = 0
    session: SessionHeaderView
    posts: list[PostView] = Field(default_factory=list)
    agents: list[AgentView] = Field(default_factory=list)
    shared_files: list[SharedFileView] = Field(default_factory=list)


class NotificationEvent(BaseModel):
    kind: NotificationKind
    title: str
    body: str
    agent_name: str | None = None
    post_id: int | None = None
    milestone_usd: float | None = None


# ---- Agent <-> Server internal RPC models ----


class WakePayload(BaseModel):
    wake_seq: int
    reason: Literal["mention", "user_post", "dm", "system_failure", "stall_nudge"]
    posts: list[PostView] = Field(default_factory=list)
    other_unread_count: int = 0
    direct_messages: list[DirectMessageView] = Field(default_factory=list)
    nudge_text: str | None = None


class AgentPollResponse(BaseModel):
    wake: WakePayload | None = None
    queued_dms: list[DirectMessageView] = Field(default_factory=list)
    cancel: bool = False
    stop: bool = False
    restart: bool = False


class StatusLineResponse(BaseModel):
    board_segment: str
    shared_segment: str
    last_seen_board_post_id: int
    last_status_shared_seq: int


class TurnEndRequest(BaseModel):
    reply_text: str = ""
    last_seen_post_id: int | None = None


class TurnEndResponse(BaseModel):
    action: Literal["idle", "continue", "paused"]
    wake: WakePayload | None = None


class CommandStartRequest(BaseModel):
    cmd_id: str
    started_mono: float
    description: str = ""
    command: str = ""


class CommandEndRequest(BaseModel):
    cmd_id: str
    ended_mono: float
    exit_code: int | None = None
    changed_paths: list[str] = Field(default_factory=list)
    deleted_paths: list[str] = Field(default_factory=list)
    output_preview: str = ""
    output_truncated: bool = False
    output_full_path: str | None = None


class HeartbeatRequest(BaseModel):
    mono: float
    wall: float


# ---- Narrow Lane 1 <-> Lane 2 Proxy & Cost Protocols ----


class ProxyGateVerdict(BaseModel):
    allowed: bool
    status_code: int = 200
    reason: str = ""
    agent_name: str | None = None
    provider_route: ProviderRoute | None = None
    model_id: str | None = None
    upstream_base_url: str | None = None
    inference_path: str | None = None
    key_env: str | None = None
    openrouter_session_uuid: str | None = None
    network_mode: NetworkMode = "open"


class UsageRecord(BaseModel):
    agent_name: str
    provider_route: ProviderRoute
    model_id: str
    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    reported_cost_usd: float | None = None
    interrupted: bool = False


class SpendSummary(BaseModel):
    agent_name: str
    agent_spend: SpendTotals
    session_total_usd: float
    new_milestone_usd: float | None = None


@runtime_checkable
class ProxyGateProvider(Protocol):
    def check_and_acquire(
        self,
        token: str,
        subpath: str,
        body: dict[str, Any],
    ) -> ProxyGateVerdict: ...

    def release(self, agent_name: str) -> None: ...


@runtime_checkable
class UsageSink(Protocol):
    def record_usage(self, record: UsageRecord) -> SpendSummary: ...


# ---- Launcher Command Plan ----


class LauncherPlan(BaseModel):
    action: Literal["start", "resume", "stop", "delete", "restart", "open"]
    session_id: str
    session_dir: str
    commands: list[str] = Field(default_factory=list)
    required_key_envs: list[str] = Field(default_factory=list)
    sentinel_nonce: str | None = None
    notes: list[str] = Field(default_factory=list)
