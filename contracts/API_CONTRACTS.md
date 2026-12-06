# `board-harness` Frozen Module & Wire Contracts

All Wave 1 test suites (`tests/server_core/`, `tests/proxy_and_cost/`, `tests/agent_and_docker/`) and all Wave 2 implementation lanes MUST code strictly against these module paths, signatures, HTTP endpoints, status codes, and SSE schemas.

---

## 1. Shared Core (`board_harness.core`)

- `board_harness.core.names`:
  - `AGENT_NAME_POOL: tuple[str, ...]` — exact 49 names matching `design/illustrations/*.svg` (excluding `folder.svg`).
  - `RESERVED_AUTHORS: frozenset[str] = frozenset({"user", "all", "system"})`
  - `draw_agent_names(count: int, rng: random.Random | None = None) -> list[str]`
  - `is_valid_agent_name(name: str) -> bool`
- `board_harness.core.scrubber`:
  - `scrub_tokens(text: str, tokens: Iterable[str]) -> str` — replaces `/proxy/<token>/` with `/proxy/[REDACTED]/` and bare tokens with `[REDACTED]`. Never used on `transcript.json`.
- `board_harness.core.catalog`:
  - `ModelSpec` (Pydantic model), `ModelCatalog`, `load_catalog(path: Path | None = None) -> ModelCatalog`
  - `catalog.resolve(name: str, effort_override: str | None = None) -> ResolvedAgentModel`
  - `catalog.default_lineup() -> list[ResolvedAgentModel]` (`[opus, gemini]`)
- `board_harness.core.config`:
  - `HarnessConfig` (Pydantic model): `sessions_base_dir`, `spend_alert_step_usd=5.0`, `max_shared_file_bytes=5_242_880`, `ignored_dirs=("...8 dirs...")`, `memory_limit="4g"`, `cpus="2"`, `pids_limit=512`, `sse_stdout_ring_bytes=16384`, `heartbeat_timeout_s=45.0`, `sleep_jump_grace_s=15.0`, `shared_poll_interval_s=2.0`, `server_port=0`.
  - `load_config(path: Path | None = None) -> HarnessConfig`
- `board_harness.core.db`:
  - `Database(db_path: Path)`: opens SQLite with `journal_mode = DELETE`, `locking_mode = EXCLUSIVE`, `synchronous = FULL`, `foreign_keys = ON`. Exposes `init_schema()`, `transaction()` context manager (`BEGIN IMMEDIATE` under reentrant lock), `query_one()`, `query_all()`, `execute()`.
- `board_harness.core.models`:
  - Pydantic v2 schemas for `SessionSnapshot`, `AgentView`, `PostView`, `DirectMessageView`, `AgentStepView`, `SharedFileView`, `SharedVersionView`, `SharedDiffView`, `SpendSummary`, `NotificationEvent`, `ProxyGateVerdict`, `UsageRecord`, `WakePayload`, `TurnEndRequest`, `TurnEndResponse`, `StatusLineResponse`, `CommandDiffRequest`, `LauncherPlan`.
  - Narrow protocols between Lane 1 and Lane 2:
    - `ProxyGateProvider`: `check_and_acquire(token: str, provider_route: str, model_id: str, path: str) -> ProxyGateVerdict` and `release(agent_name: str) -> None`.
    - `UsageSink`: `record_usage(record: UsageRecord) -> SpendSummary`.

---

## 2. Lane 1 — Server Control Plane (`board_harness.server.{board,state,shared,api}` & `board_harness.cli`)

### Python Service Entrypoints (directly testable without HTTP)
- `board_harness.server.board.mentions`:
  - `parse_mentions(body: str, valid_names: Iterable[str]) -> list[str]` — strips fenced code blocks (` ``` ` and `~~~`, >=3 chars, matching fence char & length) and `>` blockquote lines, then matches `(?<![\w])@([a-zA-Z0-9_-]+)(?![\w-])` case-insensitively against `valid_names | {"all", "user"}`. Returns deduplicated lowercase targets in order of appearance.
- `board_harness.server.board.service.BoardService(db: Database)`:
  - `MAX_POST_BYTES = 65_536`
  - `create_post(author: str, body: str, *, valid_agent_names: set[str], woke_agents: list[str] | None = None) -> PostView` — rejects empty/whitespace-only (`ValueError`) and `len(body.encode("utf-8")) > 65_536` (`ValueError`); marks post read by `author` if `author` is an agent.
  - `read_unread(agent_name: str, *, mark_read: bool = True) -> list[PostView]`
  - `read_range(agent_name: str, start: int, end: int, *, mark_read: bool = True) -> list[PostView]`
  - `list_posts(search: str | None = None, author: str | None = None) -> list[PostView]`
  - `unread_summary(agent_name: str) -> UnreadSummary` (`count`, `authors`, `mentions_you_count`, `latest_post_id`)
  - `mark_posts_read(agent_name: str, post_ids: Iterable[int]) -> None`
- `board_harness.server.state.engine.SessionEngine(db: Database, board: BoardService, shared: SharedFolderService, sse: SSEBus)`:
  - `post_from_user(body: str) -> PostView` — wakes all active (`idle`) agents (not paused/failed), arms stall nudge, emits SSE post + wake events.
  - `post_from_agent(agent_name: str, body: str) -> PostView` — parses mentions, wakes mentioned active idle peers (never author, even on `@all`), emits `@user` notification if `user` mentioned.
  - `post_system_notice(body: str, *, wake_idle_peers: bool = False, exclude_agent: str | None = None) -> PostView`
  - `send_dm_from_user(agent_name: str, body: str) -> DirectMessageView` — `idle`: wakes agent; `working`: queues mid-turn delivery; `paused`: wakes for 1 turn without changing paused flag for board; `failed`: raises `AgentFailedError` (HTTP 409).
  - `ack_wake(agent_name: str, wake_seq: int) -> bool` — transitions `wake_in_flight -> working`, marks `wake_pending_post_ids` read, marks `wake_pending_dm_ids` delivered.
  - `fetch_status_line(agent_name: str) -> StatusLineResponse` — returns board segment + shared segment and atomically updates `last_seen_board_post_id` and `last_status_shared_seq`.
  - `complete_turn(agent_name: str, reply_text: str, *, last_seen_post_id: int | None = None) -> TurnEndResponse` — records turn-end reply (`agent_to_user`, emits DM-reply notification if turn was triggered by/included a user DM; NEVER notifies on plain silent/non-DM board reply!). Atomically checks for unseen waking posts/DMs arriving after last status line -> returns `action="continue"` with new `WakePayload` or `action="idle"`. Evaluates session settlement (`quiet` vs single stall nudge vs `stalled`). If agent was paused during turn, settles to `paused`.
  - `interrupt_agent(agent_name: str) -> AgentView`
  - `pause_agent(agent_name: str) -> AgentView` (does NOT interrupt working turn)
  - `unpause_agent(agent_name: str) -> AgentView` (stays idle; unread mentions do NOT auto-wake)
  - `pause_session() -> SessionSnapshot` (interrupts all working agents, pauses session)
  - `unpause_session() -> SessionSnapshot` (all paused-by-session agents become idle, no auto-wake)
  - `mark_agent_failed(agent_name: str, reason: str, *, container_alive: bool = True) -> AgentView` (posts one `system` notice waking idle peers; excludes agent from stall check)
  - `restart_agent(agent_name: str, *, container_alive: bool = True) -> AgentView` (returns agent to `idle`, posts `system` recovery notice)
  - `resume_session() -> SessionSnapshot` (sets `stall_nudge_armed = False`, preserves paused/failed states, sets active agents `idle`, scans `/shared` for out-of-command edits)
  - `record_heartbeat(agent_name: str, wrapper_mono: float, wall_ts: float) -> None` and `check_heartbeats(now_mono: float, now_wall: float) -> list[str]` (sleep-jump safe: if wall jump exceeds monotonic delta + `sleep_jump_grace_s`, resets deadline instead of failing healthy agents).
- `board_harness.server.shared`:
  - `safety.py`: `IGNORED_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", "target", "dist", "build"})`, `safe_read_bytes(shared_root: Path, rel_path: str, max_bytes: int) -> bytes | None`, `safe_walk(shared_root: Path, max_bytes: int) -> dict[str, FileStatEntry]` (strict `O_NOFOLLOW` / `lstat`, never dereferences symlinks; symlinks recorded with `is_symlink=True, symlink_target=...`).
  - `store.py`: `BlobStore(store_dir: Path)` (`put_bytes(data) -> sha256`, `get_bytes(sha256) -> bytes`).
  - `attribution.py`: `SharedFolderService(db: Database, shared_root: Path, store_dir: Path, max_file_bytes: int = 5_242_880)`:
    - `command_started(agent_name: str, cmd_id: str, started_mono: float) -> None`
    - `command_finished(agent_name: str, cmd_id: str, ended_mono: float, changed_paths: list[str], deleted_paths: list[str]) -> list[SharedVersionView]`
    - `poll_out_of_command() -> list[SharedVersionView]` (records unattributed changes with `author=None, ambiguous=False`)
    - `unseen_changes_for(agent_name: str, since_seq: int) -> tuple[list[SharedVersionView], int]`
    - `format_status_segment(changes: list[SharedVersionView]) -> str` (empty string at 0; else `shared: N changed (file1 by heron, file2, ...)` max 5 files + `and M more`)
    - `get_diff(rel_path: str, from_version: int, to_version: int) -> SharedDiffView`
- `board_harness.server.api`:
  - `app.py`: `create_app(db, engine, board, shared, sse, vault, proxy, session_secret, agent_tokens, ...) -> FastAPI`
  - **Auth & Security Middleware (`auth.py`):**
    - `Host` and `Origin` (when present) on `/api/*` and `/` MUST match `localhost` or `localhost:<port>` (`127.0.0.1` rejected on browser Origin/Host unless explicitly `localhost`, per `SPEC.md` line 297 — allow `testserver` ONLY when `testing=True`). Invalid Host/Origin -> `403`.
    - `POST /api/auth/exchange` (`{"nonce": "..."}`) -> validates single-use nonce, marks used, sets `Set-Cookie: bh_session=<secret>; HttpOnly; SameSite=Lax; Path=/`. Reused/invalid nonce -> `401`.
    - All `/api/*` routes (except `/api/auth/exchange` and `/api/health`) require valid `bh_session` cookie OR `Authorization: Bearer <session_secret>`. Agent tokens on `/api/*` -> `401`/`403`.
    - All `/agent/*` routes require `Authorization: Bearer <agent_token>` matching a registered agent; session secret on `/agent/*` -> `401`.
  - **User REST & SSE Routes (`routes_user.py`):**
    - `GET /api/snapshot` -> `SessionSnapshot`
    - `GET /api/events` -> SSE stream (`Last-Event-ID` header replay; emits `resync_required` if gap/unknown ID; heartbeats `: ping\n\n`)
    - `GET /api/posts?search=&author=` -> `list[PostView]`
    - `POST /api/posts` (`{"body": "..."}`) -> `201 PostView`
    - `POST /api/agents/{name}/messages` (`{"body": "..."}`) -> `201 DirectMessageView` (409 if failed)
    - `POST /api/agents/{name}/interrupt` -> `AgentView`
    - `POST /api/agents/{name}/pause` -> `AgentView`
    - `POST /api/agents/{name}/unpause` -> `AgentView`
    - `POST /api/agents/{name}/restart` -> `AgentView` (409 with CLI hint if `container_alive == False`)
    - `GET /api/agents/{name}/transcript` -> `list[AgentStepView]`
    - `GET /api/agents/{name}/commands/{cmd_id}/output` -> `{"cmd_id": "...", "output": "..."}` (full unbuffered output)
    - `POST /api/session/pause` -> `SessionSnapshot`
    - `POST /api/session/unpause` -> `SessionSnapshot`
    - `POST /api/session/stop` -> `{"stopping": true}`
    - `POST /api/auth/nonce` (CLI `open`, requires Bearer session secret) -> `{"nonce": "...", "url": "http://localhost:<port>/#<nonce>"}`
    - `GET /api/shared/files` -> `list[SharedFileView]`
    - `GET /api/shared/file?path=...&version=...` -> `SharedFileContentView` (symlink returns target metadata only, never target bytes)
    - `GET /api/shared/history?path=...` -> `list[SharedVersionView]`
    - `GET /api/shared/diff?path=...&from_version=...&to_version=...` -> `SharedDiffView`
  - **Agent Internal Routes (`routes_agent.py`):**
    - `GET /agent/board/read?start=&end=` -> `list[PostView]`
    - `POST /agent/board/post` (`{"body": "..."}`) -> `201 PostView`
    - `GET /agent/status-line` -> `StatusLineResponse`
    - `GET /agent/poll` -> `AgentPollResponse` (delivers pending `WakePayload`, queued mid-turn DMs, `cancel` signal, `stop` signal, `restart` signal)
    - `POST /agent/wake-ack` (`{"wake_seq": int}`) -> `{"ok": true}`
    - `POST /agent/turn-end` (`TurnEndRequest`) -> `TurnEndResponse`
    - `POST /agent/events` (activity description, step start/end, ring-buffered stdout chunks, full output path) -> `{"ok": true}`
    - `POST /agent/shared/cmd-start` & `POST /agent/shared/cmd-end` -> `{"recorded": int}`
    - `POST /agent/heartbeat` (`{"mono": float, "wall": float}`) -> `{"ok": true}`
    - `POST /agent/failed` (`{"reason": str, "container_alive": bool}`) -> `{"ok": true}`
- **SSE Notification Rules (`sse.py`):**
  - Event `notification` with `kind` in `{"mention_user", "dm_reply", "session_quiet", "session_stalled", "spend_milestone"}`.
  - MUST NOT emit `notification` on ordinary non-DM turn-end replies or silent "nothing to add" turns.

---

## 3. Lane 2 — Model Proxy, Key Vault & Spend Meter (`board_harness.server.{keys,cost,proxy}`)

- `board_harness.server.keys.vault.KeyVault`:
  - `start_unix_socket_receiver(socket_path: Path, required_keys: set[str], timeout_s: float = 30.0) -> dict[str, str]` — creates `0600` AF_UNIX socket, accepts exactly ONE connection, reads UTF-8 JSON `{key_name: key_value}`, closes & unlinks socket IMMEDIATELY (even on error), stores keys strictly in memory, never writes to disk.
  - `get(key_name: str) -> str | None`
- `board_harness.server.proxy.sanitizer`:
  - `strip_closed_mode_tools(provider_route: str, body: dict[str, Any]) -> dict[str, Any]`
    - `anthropic`: strips `tools` items whose `type` starts with `web_search` or `web_fetch` or whose `name` is `web_search`/`web_fetch`.
    - `gemini`: strips `tools` items containing `google_search`, `google_search_retrieval`, or `url_context` (both top-level & function/dict forms).
    - `openrouter`: strips `plugins` items with `id == "web"` (removing empty `plugins` list), strips `web_search_options`, strips `:online` suffix (note gate also rejects `:online`).
- `board_harness.server.proxy.gate.ProxyGate`:
  - `authorize(token: str, subpath: str, body: dict[str, Any], network_mode: str) -> AuthorizedProxyCall`
  - Rejects (`401`/`403`/`409`):
    - Unknown token -> `401`.
    - Subpath does not match agent's exact `inference_path` (`/v1/messages` for Anthropic, `/chat/completions` for Gemini/OpenRouter) -> `403`.
    - `body.get("model") != agent.model_id` (including `:online` suffix) -> `403`.
    - `"models"` key present in `body` (OpenRouter fallback array) -> `403`.
    - Server-owned agent `state != "working"` (`idle`, `paused`, `failed`, `wake_in_flight`) -> `403`.
    - Another model call already in flight for that agent (`inflight > 0`) -> `409`.
- `board_harness.server.cost.meter.CostMeter`:
  - Uses `freehand.runtime.agent.PRICING`, `base_model`, `LONG_CONTEXT_ABOVE` for `anthropic` and `gemini`.
  - Uses OpenRouter's `usage.cost` directly when present (float/int); falls back to `PRICING` only if absent, or marks `cost_known = False` (`cost_usd = 0.0`) if unpriced.
  - Tracks `input_tokens`, `cached_input_tokens`, `cache_write_tokens`, `output_tokens`, `reasoning_tokens`, `interrupted`.
  - `check_spend_milestone(total_usd: float, step_usd: float, last_milestone: int) -> int | None`.
- `board_harness.server.proxy.forwarder.ModelProxy`:
  - FastAPI router mounted at `/proxy/{token}/{subpath:path}`.
  - Replaces Anthropic `x-api-key` placeholder with real `ANTHROPIC_API_KEY`; preserves query string (`?beta=true`) and `anthropic-version` / `anthropic-beta` headers.
  - Injects `Authorization: Bearer <real_key>` for Gemini and OpenRouter, plus `x-session-id: <agent.openrouter_session_uuid>` for OpenRouter.
  - Streams SSE upstream → downstream while tapping token/cost usage (including partial usage if client disconnects / stream interrupted mid-flight).
  - Always releases `inflight` slot in `finally`, even on client disconnect or upstream error.
  - Scrubs `/proxy/<token>/` and raw tokens from all logs and error responses.

---

## 4. Lane 3 — Agent Runtime, Mac Launcher & Docker (`board_harness.{agent,launcher}`, `bin/board-harness`, `docker/`)

- `board_harness.agent.prompt`:
  - `build_agent_prompt(agent_name: str, other_names: list[str], base_prompt: str | None = None) -> str`
  - Asserts `expected_closing_sentence` from `contracts/freehand_pin.json` is present in `base_prompt` (raises `RuntimeError` if missing!). Replaces it with `A reply without a tool call ends your turn.` and appends the ~195-word descriptive paragraph from `SPEC.md` verbatim.
- `board_harness.agent.status_line`:
  - `format_board_segment(unread_count: int, authors: list[str], mentions_you: int) -> str` — `"board: 0 unread"` at zero; else e.g. `"board: 2 unread (heron, user), 1 mentions you"` (omitting `, N mentions you` when `mentions_you == 0`).
  - `combine_status_line(base_line: str, board_segment: str, shared_segment: str) -> str`
- `board_harness.agent.snapshot`:
  - `scan_shared_tree(root: Path, *, max_file_bytes: int = 5_242_880) -> dict[str, tuple[int, int]]` (skips `IGNORED_DIRS`, symlinks via `lstat`, and files `> max_file_bytes`).
  - `diff_snapshots(before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]) -> tuple[list[str], list[str]]` (`(changed_paths, deleted_paths)`).
- `board_harness.agent.wrapper`:
  - `BoardAgent(freehand.runtime.agent.Agent)` subclass overriding ONLY `status_line()` (cached per `self.meta["turn"]` so Freehand's double call advances server cursors once).
  - Configures `unbounded_connection_retries = False`, `retry_budget_s = 60`, `max_turns = None`, `max_cost_usd = None`, `pre_bash_hook` & `post_bash_hook`, `observer`.
  - Sets Anthropic `api_base = "{server_url}/proxy/{token}"`, `api_key_env = "BOARD_PROXY_TOKEN"`, `auth = "api_key"`.
  - Sets Gemini `api_base = "{server_url}/proxy/{token}"`, `auth = "none"`, `api_key_env = None`.
  - Sets OpenRouter `api_base = "{server_url}/proxy/{token}"`, `auth = "none"`, `api_key_env = None`, `send_reasoning = True`, `reasoning_effort = None`, `request_extra = {"reasoning": {"effort": effort}}`.
  - Never rewrites `transcript.json`; scrubs `/proxy/<token>/` from logs/tracebacks/events.
- `board_harness.agent.supervisor`:
  - Runs `wrapper` subprocess; clean stop (`exit 0`) -> supervisor exits `0`; non-zero crash -> posts `/agent/failed` (`container_alive=True`) and stays parked polling `/agent/poll` for `restart` or `stop`.
- `board_harness.agent.board_cli`:
  - CLI `board read`, `board read 12`, `board read 3-9`, `board post [text]` (or stdin). Formats each post with `#<id> <author> <timestamp>\n<body>`.
- `board_harness.launcher.helper`:
  - `plan_start(...)`, `plan_resume(...)`, `plan_stop(...)`, `plan_delete(...)`, `plan_restart(...)`, `plan_open(...)` -> emits shell-safe `shlex.quote`-escaped `docker` command arrays/scripts handling spaces & quotes in paths (`/Volumes/External SSD/...`).
  - Enforces exact boot sequence: copy starting files -> per-agent networks + `docker create` (`--restart=no`, `--memory`, `--cpus`, `--pids-limit`, only `/shared` & agent transcript mount) -> `docker run -d --rm` server -> sentinel mount preflight -> `docker exec -i` key hand-off -> `docker start` agents.
  - Enforces one live session via `docker ps --filter label=board-harness.role=server`.
