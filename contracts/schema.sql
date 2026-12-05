-- Canonical SQLite schema for board-harness.
-- Always opened with:
--   PRAGMA journal_mode = DELETE;
--   PRAGMA locking_mode = EXCLUSIVE;
--   PRAGMA synchronous = FULL;
--   PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS session_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    session_id TEXT NOT NULL,
    title TEXT NOT NULL,
    network_mode TEXT NOT NULL CHECK (network_mode IN ('open', 'closed')),
    status TEXT NOT NULL CHECK (status IN ('active', 'quiet', 'stalled', 'paused', 'failed')),
    stall_nudge_armed INTEGER NOT NULL DEFAULT 1 CHECK (stall_nudge_armed IN (0, 1)),
    stall_nudged_at_post_id INTEGER,
    spend_alert_step_usd REAL NOT NULL DEFAULT 5.0,
    last_alerted_milestone INTEGER NOT NULL DEFAULT 0,
    host_shared_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agents (
    name TEXT PRIMARY KEY,
    model_alias TEXT NOT NULL,
    display_name TEXT NOT NULL,
    provider_route TEXT NOT NULL CHECK (provider_route IN ('anthropic', 'gemini', 'openrouter')),
    freehand_provider TEXT NOT NULL CHECK (freehand_provider IN ('anthropic', 'openai-chat')),
    model_id TEXT NOT NULL,
    reasoning_effort TEXT NOT NULL,
    context_window INTEGER,
    state TEXT NOT NULL CHECK (state IN ('idle', 'wake_in_flight', 'working', 'paused', 'failed')),
    container_id TEXT NOT NULL DEFAULT '',
    container_alive INTEGER NOT NULL DEFAULT 1 CHECK (container_alive IN (0, 1)),
    token_hash TEXT NOT NULL UNIQUE,
    openrouter_session_uuid TEXT NOT NULL,
    turn_number INTEGER NOT NULL DEFAULT 0,
    turn_started_at TEXT,
    last_seen_board_post_id INTEGER NOT NULL DEFAULT 0,
    last_status_shared_seq INTEGER NOT NULL DEFAULT 0,
    wake_in_flight_seq INTEGER NOT NULL DEFAULT 0,
    wake_pending_post_ids_json TEXT NOT NULL DEFAULT '[]',
    wake_pending_dm_ids_json TEXT NOT NULL DEFAULT '[]',
    wake_reason TEXT,
    wake_prompt TEXT,
    last_heartbeat_mono REAL,
    last_heartbeat_wall REAL,
    current_activity_desc TEXT,
    current_activity_cmd TEXT,
    current_activity_started_at TEXT,
    last_failure_reason TEXT,
    last_failed_at TEXT,
    last_restarted_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    mentions_json TEXT NOT NULL DEFAULT '[]',
    woke_agents_json TEXT NOT NULL DEFAULT '[]',
    notified_user INTEGER NOT NULL DEFAULT 0 CHECK (notified_user IN (0, 1)),
    referenced_files_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS post_reads (
    agent_name TEXT NOT NULL REFERENCES agents(name) ON DELETE CASCADE,
    post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    read_at TEXT NOT NULL,
    PRIMARY KEY (agent_name, post_id)
);

CREATE TABLE IF NOT EXISTS direct_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_name TEXT NOT NULL REFERENCES agents(name) ON DELETE CASCADE,
    direction TEXT NOT NULL CHECK (direction IN ('user_to_agent', 'agent_to_user')),
    body TEXT NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0 CHECK (delivered IN (0, 1)),
    turn_number INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dm_agent_created ON direct_messages(agent_name, id);

CREATE TABLE IF NOT EXISTS agent_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_name TEXT NOT NULL REFERENCES agents(name) ON DELETE CASCADE,
    turn_number INTEGER NOT NULL,
    step_kind TEXT NOT NULL CHECK (step_kind IN ('command', 'assistant', 'notice', 'error')),
    cmd_id TEXT,
    description TEXT NOT NULL DEFAULT '',
    command TEXT NOT NULL DEFAULT '',
    exit_code INTEGER,
    output_preview TEXT NOT NULL DEFAULT '',
    output_truncated INTEGER NOT NULL DEFAULT 0 CHECK (output_truncated IN (0, 1)),
    output_full_path TEXT,
    linked_post_id INTEGER,
    linked_file_path TEXT,
    linked_file_version INTEGER,
    started_at TEXT NOT NULL,
    ended_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_steps_agent_id ON agent_steps(agent_name, id);
CREATE INDEX IF NOT EXISTS idx_steps_cmd_id ON agent_steps(agent_name, cmd_id);

CREATE TABLE IF NOT EXISTS spend_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_name TEXT NOT NULL REFERENCES agents(name) ON DELETE CASCADE,
    provider_route TEXT NOT NULL,
    model_id TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    cost_known INTEGER NOT NULL DEFAULT 1 CHECK (cost_known IN (0, 1)),
    interrupted INTEGER NOT NULL DEFAULT 0 CHECK (interrupted IN (0, 1)),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_spend_agent ON spend_ledger(agent_name, id);

CREATE TABLE IF NOT EXISTS shared_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    version_num INTEGER NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('created', 'modified', 'deleted', 'renamed')),
    old_path TEXT,
    blob_sha256 TEXT,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    is_symlink INTEGER NOT NULL DEFAULT 0 CHECK (is_symlink IN (0, 1)),
    symlink_target TEXT,
    author TEXT,
    ambiguous INTEGER NOT NULL DEFAULT 0 CHECK (ambiguous IN (0, 1)),
    summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shared_path_seq ON shared_events(path, seq);

CREATE TABLE IF NOT EXISTS sse_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_nonces (
    nonce_hash TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    used_at TEXT
);
