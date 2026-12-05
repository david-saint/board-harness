import type {
  AgentStepView,
  AgentView,
  DirectMessageView,
  PostView,
  PublicAgentState,
  SessionHeaderView,
  SessionSnapshot,
  SharedFileView,
  SharedVersionView,
  SpendTotals,
} from "../api/types";

export interface SessionStoreState {
  snapshot: SessionSnapshot | null;
  liveOutputByAgent: Record<string, string>;
  liveOutputCmdIdByAgent: Record<string, string>;
  transcriptsByAgent: Record<string, AgentStepView[]>;
  sharedRevision: number;
  snapshotRefreshSeq: number;
  stopping: boolean;
}

export const INITIAL_STORE_STATE: SessionStoreState = {
  snapshot: null,
  liveOutputByAgent: {},
  liveOutputCmdIdByAgent: {},
  transcriptsByAgent: {},
  sharedRevision: 0,
  snapshotRefreshSeq: 0,
  stopping: false,
};

const MAX_LIVE_OUTPUT_CHARS = 16384;

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function toPublicState(raw: unknown): PublicAgentState | null {
  if (raw === "working" || raw === "wake_in_flight") return "working";
  if (raw === "idle" || raw === "paused" || raw === "failed") return raw;
  return null;
}

function upsertPost(posts: PostView[], next: PostView): PostView[] {
  const idx = posts.findIndex((p) => p.id === next.id);
  if (idx >= 0) {
    const copy = posts.slice();
    copy[idx] = next;
    return copy;
  }
  const copy = [...posts, next];
  copy.sort((a, b) => a.id - b.id);
  return copy;
}

function upsertDM(
  list: DirectMessageView[],
  next: DirectMessageView,
): DirectMessageView[] {
  const idx = list.findIndex((m) => m.id === next.id);
  if (idx >= 0) {
    const copy = list.slice();
    copy[idx] = next;
    return copy;
  }
  const copy = [...list, next];
  copy.sort((a, b) => a.id - b.id);
  return copy;
}

function upsertStep(list: AgentStepView[], next: AgentStepView): AgentStepView[] {
  const idx = list.findIndex(
    (s) =>
      (next.id > 0 && s.id === next.id) ||
      (next.cmd_id !== null && s.cmd_id === next.cmd_id),
  );
  if (idx >= 0) {
    const copy = list.slice();
    copy[idx] = { ...copy[idx], ...next };
    return copy;
  }
  const copy = [...list, next];
  copy.sort((a, b) => a.id - b.id);
  return copy;
}

function mergeStepLists(
  existing: AgentStepView[],
  incoming: AgentStepView[],
): AgentStepView[] {
  if (incoming.length === 0) return existing;
  let merged = existing;
  for (const step of incoming) {
    merged = upsertStep(merged, step);
  }
  return merged;
}

function mergeDMLists(
  existing: DirectMessageView[],
  incoming: DirectMessageView[],
): DirectMessageView[] {
  if (incoming.length === 0) return existing;
  let merged = existing;
  for (const dm of incoming) {
    merged = upsertDM(merged, dm);
  }
  return merged;
}

function upsertSharedFileFromVersion(
  files: SharedFileView[],
  v: SharedVersionView,
): SharedFileView[] {
  const idx = files.findIndex((f) => f.path === v.path);
  const existing = idx >= 0 ? files[idx] : null;
  const updated: SharedFileView = {
    path: v.path,
    version_count: existing
      ? Math.max(existing.version_count, v.version_num)
      : v.version_num,
    latest_version: existing
      ? Math.max(existing.latest_version, v.version_num)
      : v.version_num,
    size_bytes: v.size_bytes,
    is_symlink: v.is_symlink,
    symlink_target: v.symlink_target,
    deleted: v.event_type === "deleted",
    last_author: v.author,
    last_ambiguous: v.ambiguous,
    last_updated_at: v.created_at,
  };
  if (idx >= 0) {
    const copy = files.slice();
    copy[idx] = updated;
    return copy;
  }
  return [updated, ...files];
}

function isPostLike(obj: Record<string, unknown>): obj is Record<string, unknown> {
  return (
    typeof obj.id === "number" &&
    typeof obj.author === "string" &&
    typeof obj.body === "string" &&
    typeof obj.created_at === "string"
  );
}

function isDMLike(obj: Record<string, unknown>): boolean {
  return (
    typeof obj.id === "number" &&
    typeof obj.agent_name === "string" &&
    (obj.direction === "user_to_agent" || obj.direction === "agent_to_user") &&
    typeof obj.body === "string"
  );
}

function isStepLike(obj: Record<string, unknown>): boolean {
  return (
    typeof obj.agent_name === "string" &&
    typeof obj.step_kind === "string" &&
    typeof obj.started_at === "string"
  );
}

function isFullAgentView(obj: Record<string, unknown>): boolean {
  return (
    typeof obj.name === "string" &&
    typeof obj.display_name === "string" &&
    typeof obj.state === "string" &&
    Array.isArray(obj.recent_steps)
  );
}

function isSharedVersionLike(obj: Record<string, unknown>): boolean {
  return (
    typeof obj.path === "string" &&
    typeof obj.version_num === "number" &&
    typeof obj.event_type === "string"
  );
}

function isSharedFileLike(obj: Record<string, unknown>): boolean {
  return (
    typeof obj.path === "string" &&
    typeof obj.version_count === "number" &&
    typeof obj.latest_version === "number"
  );
}

function isSnapshotLike(obj: Record<string, unknown>): boolean {
  return (
    asRecord(obj.session) !== null &&
    Array.isArray(obj.posts) &&
    Array.isArray(obj.agents) &&
    Array.isArray(obj.shared_files)
  );
}

function clipTail(text: string, maxChars: number): string {
  if (text.length <= maxChars) return text;
  return text.slice(text.length - maxChars);
}

export interface DeltaApplyResult {
  state: SessionStoreState;
  needsSnapshotRefresh: boolean;
}

export function applySnapshot(
  prev: SessionStoreState,
  snapshot: SessionSnapshot,
): SessionStoreState {
  const nextLiveOutput: Record<string, string> = { ...prev.liveOutputByAgent };
  const nextLiveCmdId: Record<string, string> = {
    ...prev.liveOutputCmdIdByAgent,
  };
  let nextTranscripts = prev.transcriptsByAgent;

  for (const agent of snapshot.agents) {
    if (agent.state !== "working" || !agent.current_activity_cmd) {
      delete nextLiveOutput[agent.name];
      delete nextLiveCmdId[agent.name];
    } else {
      // Seed live output from running step preview if present and buffer empty or command changed
      const runningStep = agent.recent_steps.find(
        (s) => s.step_kind === "command" && s.ended_at === null,
      );
      if (runningStep) {
        const prevCmdId = nextLiveCmdId[agent.name];
        if (runningStep.cmd_id && prevCmdId && prevCmdId !== runningStep.cmd_id) {
          nextLiveOutput[agent.name] = runningStep.output_preview || "";
        } else if (runningStep.output_preview && !nextLiveOutput[agent.name]) {
          nextLiveOutput[agent.name] = runningStep.output_preview;
        }
        if (runningStep.cmd_id) {
          nextLiveCmdId[agent.name] = runningStep.cmd_id;
        }
      }
    }

    if (nextTranscripts[agent.name] && agent.recent_steps.length > 0) {
      nextTranscripts = {
        ...nextTranscripts,
        [agent.name]: mergeStepLists(
          nextTranscripts[agent.name],
          agent.recent_steps,
        ),
      };
    }
  }
  return {
    ...prev,
    snapshot,
    liveOutputByAgent: nextLiveOutput,
    liveOutputCmdIdByAgent: nextLiveCmdId,
    transcriptsByAgent: nextTranscripts,
    sharedRevision: prev.sharedRevision + 1,
  };
}

export function applyAgentUpdate(
  prev: SessionStoreState,
  agent: AgentView,
): SessionStoreState {
  if (!prev.snapshot) return prev;
  const agents = prev.snapshot.agents.map((a) =>
    a.name === agent.name
      ? {
          ...a,
          ...agent,
          spend: agent.spend ? { ...a.spend, ...agent.spend } : a.spend,
          // Never erase already-loaded steps/DMs when receiving slim agent_state updates.
          recent_steps: mergeStepLists(a.recent_steps, agent.recent_steps),
          direct_messages: mergeDMLists(
            a.direct_messages,
            agent.direct_messages,
          ),
        }
      : a,
  );
  const nextLive = { ...prev.liveOutputByAgent };
  const nextLiveCmdId = { ...prev.liveOutputCmdIdByAgent };
  if (agent.state !== "working" || !agent.current_activity_cmd) {
    delete nextLive[agent.name];
    delete nextLiveCmdId[agent.name];
  }
  const existingTranscript = prev.transcriptsByAgent[agent.name];
  const nextTranscripts =
    existingTranscript && agent.recent_steps.length > 0
      ? {
          ...prev.transcriptsByAgent,
          [agent.name]: mergeStepLists(existingTranscript, agent.recent_steps),
        }
      : prev.transcriptsByAgent;

  return {
    ...prev,
    snapshot: { ...prev.snapshot, agents },
    liveOutputByAgent: nextLive,
    liveOutputCmdIdByAgent: nextLiveCmdId,
    transcriptsByAgent: nextTranscripts,
  };
}

export function applyPostCreated(
  prev: SessionStoreState,
  post: PostView,
): SessionStoreState {
  if (!prev.snapshot) return prev;
  return {
    ...prev,
    snapshot: {
      ...prev.snapshot,
      posts: upsertPost(prev.snapshot.posts, post),
    },
  };
}

export function applyDirectMessageCreated(
  prev: SessionStoreState,
  dm: DirectMessageView,
): SessionStoreState {
  if (!prev.snapshot) return prev;
  const agents = prev.snapshot.agents.map((a) =>
    a.name === dm.agent_name
      ? { ...a, direct_messages: upsertDM(a.direct_messages, dm) }
      : a,
  );
  return {
    ...prev,
    snapshot: { ...prev.snapshot, agents },
  };
}

export function applyTranscriptLoaded(
  prev: SessionStoreState,
  agentName: string,
  steps: AgentStepView[],
): SessionStoreState {
  return {
    ...prev,
    transcriptsByAgent: {
      ...prev.transcriptsByAgent,
      [agentName]: steps,
    },
  };
}

export function applyFullCommandOutput(
  prev: SessionStoreState,
  agentName: string,
  cmdId: string,
  fullOutput: string,
): SessionStoreState {
  const patchList = (list: AgentStepView[]) =>
    list.map((s) =>
      s.cmd_id === cmdId
        ? { ...s, output_preview: fullOutput, output_truncated: false }
        : s,
    );

  const nextTranscripts = prev.transcriptsByAgent[agentName]
    ? {
        ...prev.transcriptsByAgent,
        [agentName]: patchList(prev.transcriptsByAgent[agentName]),
      }
    : prev.transcriptsByAgent;

  if (!prev.snapshot) {
    return { ...prev, transcriptsByAgent: nextTranscripts };
  }

  const agents = prev.snapshot.agents.map((a) =>
    a.name === agentName
      ? { ...a, recent_steps: patchList(a.recent_steps) }
      : a,
  );

  return {
    ...prev,
    snapshot: { ...prev.snapshot, agents },
    transcriptsByAgent: nextTranscripts,
  };
}

/**
 * Applies an incoming SSE delta frame to store state.
 * Returns `needsSnapshotRefresh: true` if the event shape is partial/unrecognized
 * so the caller can perform a debounced `/api/snapshot` sync without dropping data.
 */
export function applySSEDelta(
  prev: SessionStoreState,
  eventType: string,
  rawPayload: unknown,
  eventId: string | null,
): DeltaApplyResult {
  const snap = prev.snapshot;
  if (!snap) {
    return { state: prev, needsSnapshotRefresh: true };
  }

  const parsedId = eventId ? Number.parseInt(eventId, 10) : NaN;
  const nextLastEventId =
    Number.isFinite(parsedId) && parsedId > snap.last_event_id
      ? parsedId
      : snap.last_event_id;

  const baseSnap: SessionSnapshot =
    nextLastEventId !== snap.last_event_id
      ? { ...snap, last_event_id: nextLastEventId }
      : snap;
  let state: SessionStoreState = { ...prev, snapshot: baseSnap };

  const rec = asRecord(rawPayload);
  if (!rec) {
    return { state, needsSnapshotRefresh: true };
  }

  // Unwrap common `{ payload: ... }` / `{ data: ... }` envelopes
  const inner = asRecord(rec.payload) ?? asRecord(rec.data) ?? rec;

  // Full snapshot replacement
  if (eventType === "snapshot" || isSnapshotLike(inner)) {
    return {
      state: applySnapshot(state, inner as unknown as SessionSnapshot),
      needsSnapshotRefresh: false,
    };
  }

  // Session stopping
  if (eventType === "session_stopping" || inner.stopping === true) {
    return {
      state: { ...state, stopping: true },
      needsSnapshotRefresh: false,
    };
  }

  // Board post delta
  if (
    eventType === "post" ||
    eventType === "post_created" ||
    eventType === "board_post"
  ) {
    const candidate = asRecord(inner.post) ?? inner;
    if (isPostLike(candidate)) {
      const post = candidate as unknown as PostView;
      return {
        state: applyPostCreated(state, post),
        needsSnapshotRefresh: false,
      };
    }
    return { state, needsSnapshotRefresh: true };
  }

  // Direct message / reply delta
  if (
    eventType === "dm" ||
    eventType === "dm_created" ||
    eventType === "direct_message" ||
    eventType === "reply" ||
    eventType === "turn_reply"
  ) {
    const candidate =
      asRecord(inner.dm) ?? asRecord(inner.message) ?? inner;
    if (isDMLike(candidate)) {
      return {
        state: applyDirectMessageCreated(
          state,
          candidate as unknown as DirectMessageView,
        ),
        needsSnapshotRefresh: false,
      };
    }
    return { state, needsSnapshotRefresh: true };
  }

  // Spend update delta
  if (
    eventType === "spend" ||
    eventType === "spend_update" ||
    eventType === "spend_updated" ||
    eventType === "usage"
  ) {
    const agentName =
      typeof inner.agent_name === "string" ? inner.agent_name : null;
    const agentSpend = asRecord(inner.agent_spend) as SpendTotals | null;
    const sessionTotal =
      typeof inner.session_total_usd === "number"
        ? inner.session_total_usd
        : typeof inner.spend_usd === "number"
          ? inner.spend_usd
          : null;

    if (agentName || sessionTotal !== null) {
      const agents = baseSnap.agents.map((a) =>
        agentName && a.name === agentName && agentSpend
          ? { ...a, spend: { ...a.spend, ...agentSpend } }
          : a,
      );
      const session: SessionHeaderView =
        sessionTotal !== null
          ? { ...baseSnap.session, spend_usd: sessionTotal }
          : baseSnap.session;
      return {
        state: { ...state, snapshot: { ...baseSnap, session, agents } },
        needsSnapshotRefresh: false,
      };
    }
    return { state, needsSnapshotRefresh: true };
  }

  // Session header update delta
  if (
    eventType === "session" ||
    eventType === "session_state" ||
    eventType === "session_updated" ||
    eventType === "session_status"
  ) {
    const candidate = asRecord(inner.session) ?? inner;
    const nextSession: SessionHeaderView = {
      ...baseSnap.session,
      ...(typeof candidate.title === "string" ? { title: candidate.title } : {}),
      ...(typeof candidate.status === "string"
        ? { status: candidate.status as SessionHeaderView["status"] }
        : {}),
      ...(typeof candidate.network_mode === "string"
        ? {
            network_mode:
              candidate.network_mode as SessionHeaderView["network_mode"],
          }
        : {}),
      ...(typeof candidate.spend_usd === "number"
        ? { spend_usd: candidate.spend_usd }
        : {}),
      ...(typeof candidate.updated_at === "string"
        ? { updated_at: candidate.updated_at }
        : {}),
    };
    return {
      state: { ...state, snapshot: { ...baseSnap, session: nextSession } },
      needsSnapshotRefresh: false,
    };
  }

  // Shared folder delta
  if (
    eventType === "shared" ||
    eventType === "shared_change" ||
    eventType === "shared_updated" ||
    eventType === "shared_changed" ||
    eventType === "shared_event" ||
    eventType === "shared_version" ||
    eventType === "shared_files"
  ) {
    let nextFiles = baseSnap.shared_files;
    let handled = false;
    if (Array.isArray(inner.files)) {
      nextFiles = inner.files as SharedFileView[];
      handled = true;
    } else if (Array.isArray(inner.versions)) {
      for (const item of inner.versions) {
        const vRec = asRecord(item);
        if (vRec && isSharedVersionLike(vRec)) {
          nextFiles = upsertSharedFileFromVersion(
            nextFiles,
            vRec as unknown as SharedVersionView,
          );
          handled = true;
        }
      }
    } else if (isSharedFileLike(inner)) {
      const f = inner as unknown as SharedFileView;
      const idx = nextFiles.findIndex((x) => x.path === f.path);
      if (idx >= 0) {
        nextFiles = nextFiles.slice();
        nextFiles[idx] = f;
      } else {
        nextFiles = [f, ...nextFiles];
      }
      handled = true;
    } else {
      const vCandidate = asRecord(inner.version) ?? inner;
      if (isSharedVersionLike(vCandidate)) {
        nextFiles = upsertSharedFileFromVersion(
          nextFiles,
          vCandidate as unknown as SharedVersionView,
        );
        handled = true;
      }
    }
    return {
      state: {
        ...state,
        snapshot: { ...baseSnap, shared_files: nextFiles },
        sharedRevision: state.sharedRevision + 1,
      },
      needsSnapshotRefresh: !handled,
    };
  }

  // Live command stdout chunks / step / activity / agent updates
  const stepCandidate = asRecord(inner.step) ?? (isStepLike(inner) ? inner : null);
  const agentCandidate =
    asRecord(inner.agent) ?? (isFullAgentView(inner) ? inner : null);

  if (agentCandidate && isFullAgentView(agentCandidate)) {
    return {
      state: applyAgentUpdate(state, agentCandidate as unknown as AgentView),
      needsSnapshotRefresh: false,
    };
  }

  if (stepCandidate && isStepLike(stepCandidate)) {
    const step = stepCandidate as unknown as AgentStepView;
    const agents = baseSnap.agents.map((a) => {
      if (a.name !== step.agent_name) return a;
      const isActiveCmd = step.step_kind === "command" && step.ended_at === null;
      return {
        ...a,
        turn_number: Math.max(a.turn_number, step.turn_number),
        recent_steps: upsertStep(a.recent_steps, step),
        ...(isActiveCmd
          ? {
              current_activity_desc: step.description || a.current_activity_desc,
              current_activity_cmd: step.command || a.current_activity_cmd,
              current_activity_started_at: step.started_at,
            }
          : step.step_kind === "command" && step.ended_at !== null
            ? {
                current_activity_desc: null,
                current_activity_cmd: null,
                current_activity_started_at: null,
              }
            : {}),
      };
    });

    const nextLive = { ...state.liveOutputByAgent };
    const nextLiveCmdId = { ...state.liveOutputCmdIdByAgent };
    if (step.step_kind === "command") {
      if (step.ended_at === null) {
        const prevCmdId = nextLiveCmdId[step.agent_name];
        const switchedCmd = Boolean(
          step.cmd_id && prevCmdId && prevCmdId !== step.cmd_id,
        );
        nextLive[step.agent_name] = clipTail(
          switchedCmd
            ? step.output_preview || ""
            : step.output_preview || nextLive[step.agent_name] || "",
          MAX_LIVE_OUTPUT_CHARS,
        );
        if (step.cmd_id) {
          nextLiveCmdId[step.agent_name] = step.cmd_id;
        }
      } else {
        delete nextLive[step.agent_name];
        delete nextLiveCmdId[step.agent_name];
      }
    }

    const existingTranscript = state.transcriptsByAgent[step.agent_name];
    const nextTranscripts = existingTranscript
      ? {
          ...state.transcriptsByAgent,
          [step.agent_name]: upsertStep(existingTranscript, step),
        }
      : state.transcriptsByAgent;

    return {
      state: {
        ...state,
        snapshot: { ...baseSnap, agents },
        liveOutputByAgent: nextLive,
        liveOutputCmdIdByAgent: nextLiveCmdId,
        transcriptsByAgent: nextTranscripts,
      },
      needsSnapshotRefresh: false,
    };
  }

  // Partial / slim agent update (state, activity, live command_output, wake, failure, restart)
  const agentName =
    typeof inner.agent_name === "string"
      ? inner.agent_name
      : typeof inner.name === "string"
        ? inner.name
        : null;

  if (agentName) {
    const target = baseSnap.agents.find((a) => a.name === agentName);
    if (target) {
      const nextLive = { ...state.liveOutputByAgent };
      const nextLiveCmdId = { ...state.liveOutputCmdIdByAgent };
      const cmdId = typeof inner.cmd_id === "string" ? inner.cmd_id : null;
      const chunk =
        typeof inner.chunk === "string"
          ? inner.chunk
          : typeof inner.stdout === "string"
            ? inner.stdout
            : typeof inner.output === "string"
              ? inner.output
              : null;
      const previewReplace =
        typeof inner.output_preview === "string" ? inner.output_preview : null;
      const outputTruncated =
        typeof inner.output_truncated === "boolean"
          ? inner.output_truncated
          : undefined;

      if (eventType === "command_start") {
        nextLive[agentName] = "";
        if (cmdId) nextLiveCmdId[agentName] = cmdId;
      } else if (previewReplace !== null) {
        nextLive[agentName] = clipTail(previewReplace, MAX_LIVE_OUTPUT_CHARS);
        if (cmdId) nextLiveCmdId[agentName] = cmdId;
      } else if (chunk !== null) {
        const switchedCmd = Boolean(
          cmdId && nextLiveCmdId[agentName] && nextLiveCmdId[agentName] !== cmdId,
        );
        nextLive[agentName] = clipTail(
          (switchedCmd ? "" : nextLive[agentName] ?? "") + chunk,
          MAX_LIVE_OUTPUT_CHARS,
        );
        if (cmdId) nextLiveCmdId[agentName] = cmdId;
      }

      const publicState = toPublicState(inner.state);
      const spendPatch = asRecord(inner.spend) as Partial<SpendTotals> | null;
      let nextRecentSteps = target.recent_steps;
      let nextTranscripts = state.transcriptsByAgent;

      // Keep running command step preview synchronized with live command_output frames
      if (
        (eventType === "command_output" || eventType === "stdout") &&
        cmdId &&
        nextLive[agentName] !== undefined
      ) {
        const livePreview = nextLive[agentName];
        const patchRunningStep = (list: AgentStepView[]) =>
          list.map((s) =>
            s.cmd_id === cmdId && s.ended_at === null
              ? {
                  ...s,
                  output_preview: livePreview,
                  ...(outputTruncated !== undefined
                    ? { output_truncated: outputTruncated }
                    : {}),
                }
              : s,
          );
        nextRecentSteps = patchRunningStep(target.recent_steps);
        if (nextTranscripts[agentName]) {
          nextTranscripts = {
            ...nextTranscripts,
            [agentName]: patchRunningStep(nextTranscripts[agentName]),
          };
        }
      }

      const patched: AgentView = {
        ...target,
        recent_steps: nextRecentSteps,
        ...(typeof inner.display_name === "string"
          ? { display_name: inner.display_name }
          : {}),
        ...(typeof inner.model_alias === "string"
          ? { model_alias: inner.model_alias }
          : {}),
        ...(typeof inner.provider_route === "string"
          ? { provider_route: inner.provider_route as AgentView["provider_route"] }
          : {}),
        ...(typeof inner.freehand_provider === "string"
          ? {
              freehand_provider:
                inner.freehand_provider as AgentView["freehand_provider"],
            }
          : {}),
        ...(typeof inner.model_id === "string"
          ? { model_id: inner.model_id }
          : {}),
        ...(typeof inner.reasoning_effort === "string"
          ? { reasoning_effort: inner.reasoning_effort }
          : {}),
        ...(spendPatch ? { spend: { ...target.spend, ...spendPatch } } : {}),
        ...(publicState ? { state: publicState } : {}),
        ...(typeof inner.internal_state === "string"
          ? {
              internal_state:
                inner.internal_state as AgentView["internal_state"],
            }
          : {}),
        ...(typeof inner.container_alive === "boolean"
          ? { container_alive: inner.container_alive }
          : {}),
        ...(typeof inner.turn_number === "number"
          ? { turn_number: inner.turn_number }
          : {}),
        ...(inner.turn_started_at !== undefined
          ? { turn_started_at: inner.turn_started_at as string | null }
          : {}),
        ...(inner.current_activity_desc !== undefined
          ? {
              current_activity_desc:
                inner.current_activity_desc as string | null,
            }
          : typeof inner.description === "string" &&
              (eventType === "command_start" ||
                eventType === "agent_activity" ||
                eventType === "agent_event")
            ? { current_activity_desc: inner.description }
            : {}),
        ...(inner.current_activity_cmd !== undefined
          ? {
              current_activity_cmd: inner.current_activity_cmd as string | null,
            }
          : typeof inner.command === "string" &&
              (eventType === "command_start" ||
                eventType === "agent_activity" ||
                eventType === "agent_event")
            ? { current_activity_cmd: inner.command }
            : {}),
        ...(inner.current_activity_started_at !== undefined
          ? {
              current_activity_started_at:
                inner.current_activity_started_at as string | null,
            }
          : typeof inner.started_at === "string" &&
              (eventType === "command_start" ||
                eventType === "agent_activity" ||
                eventType === "agent_event")
            ? { current_activity_started_at: inner.started_at }
            : {}),
        ...(inner.last_failure_reason !== undefined
          ? {
              last_failure_reason: inner.last_failure_reason as string | null,
            }
          : typeof inner.reason === "string" && eventType === "agent_failed"
            ? { last_failure_reason: inner.reason }
            : {}),
        ...(inner.last_failed_at !== undefined
          ? { last_failed_at: inner.last_failed_at as string | null }
          : {}),
        ...(inner.last_restarted_at !== undefined
          ? { last_restarted_at: inner.last_restarted_at as string | null }
          : {}),
      };

      if (
        eventType === "command_end" ||
        patched.state !== "working" ||
        inner.current_activity_cmd === null
      ) {
        if (eventType === "command_end") {
          patched.current_activity_desc = null;
          patched.current_activity_cmd = null;
          patched.current_activity_started_at = null;
        }
        delete nextLive[agentName];
        delete nextLiveCmdId[agentName];
      }

      const agents = baseSnap.agents.map((a) =>
        a.name === agentName ? patched : a,
      );
      return {
        state: {
          ...state,
          snapshot: { ...baseSnap, agents },
          liveOutputByAgent: nextLive,
          liveOutputCmdIdByAgent: nextLiveCmdId,
          transcriptsByAgent: nextTranscripts,
        },
        needsSnapshotRefresh:
          eventType === "command_end" ||
          eventType === "agent_failed" ||
          eventType === "agent_restarted",
      };
    }
  }

  return { state, needsSnapshotRefresh: true };
}
