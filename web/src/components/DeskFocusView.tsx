import {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { FormEvent } from "react";
import type { AgentStepView, AgentView, PublicAgentState } from "../api/types";
import {
  extractProgressPercent,
  formatAgentSpend,
  formatDuration,
  formatProviderLabel,
  formatTime,
} from "../utils/format";
import { attachScrollReveal } from "../utils/scrollReveal";
import { AgentPortrait } from "./AgentPortrait";
import {
  BackToRowIcon,
  ChevronDownIcon,
  ChevronUpIcon,
  InterruptIcon,
  PauseIcon,
  PlayIcon,
  RestartIcon,
  ReturnKeyIcon,
} from "./Icons";
import { RichMessageField } from "./RichMessageField";
import {
  getStateLabel,
  getStateLabelColor,
  StateMark,
} from "./StateMark";

interface DeskFocusViewProps {
  agent: AgentView;
  agentNames: string[];
  transcript: AgentStepView[] | undefined;
  transcriptLoading: boolean;
  liveOutput: string;
  nowMs: number;
  stopping: boolean;
  sessionPaused: boolean;
  onBackToRow: () => void;
  onInterrupt: (name: string) => Promise<void>;
  onPause: (name: string) => Promise<void>;
  onUnpause: (name: string) => Promise<void>;
  onRestart: (name: string) => Promise<void>;
  onSendDM: (name: string, body: string) => Promise<void>;
  onLoadFullOutput: (name: string, cmdId: string) => Promise<void>;
  onJumpToPost: (postId: number) => void;
  onOpenSharedFile: (path: string) => void;
}

interface TurnGroup {
  turn: number;
  startedAt: string | null;
  endedAt: string | null;
  steps: AgentStepView[];
}

function groupStepsByTurn(steps: AgentStepView[]): TurnGroup[] {
  const byTurn = new Map<number, AgentStepView[]>();
  const sorted = [...steps].sort((a, b) => a.id - b.id);
  for (const step of sorted) {
    const bucket = byTurn.get(step.turn_number);
    if (bucket) bucket.push(step);
    else byTurn.set(step.turn_number, [step]);
  }
  return Array.from(byTurn.entries())
    .sort((a, b) => a[0] - b[0])
    .map(([turn, list]) => ({
      turn,
      startedAt: list[0]?.started_at ?? null,
      endedAt: list[list.length - 1]?.ended_at ?? list[list.length - 1]?.started_at ?? null,
      steps: list,
    }));
}

function getFocusDmHint(
  name: string,
  state: PublicAgentState,
  sessionPaused = false,
): string {
  if (state === "failed") {
    return `Cannot message ${name} while failed. Restart it first.`;
  }
  if (sessionPaused) {
    return "Session is paused. Unpause to message.";
  }
  switch (state) {
    case "working":
      return `${name} is mid-turn: it reads this at its next step.`;
    case "idle":
      return `It wakes ${name}.`;
    case "paused":
      return `Runs one turn without unpausing ${name} from the board.`;
  }
}

export function DeskFocusView({
  agent,
  agentNames,
  transcript,
  transcriptLoading,
  liveOutput,
  nowMs,
  stopping,
  sessionPaused,
  onBackToRow,
  onInterrupt,
  onPause,
  onUnpause,
  onRestart,
  onSendDM,
  onLoadFullOutput,
  onJumpToPost,
  onOpenSharedFile,
}: DeskFocusViewProps) {
  const [showEarlierTurns, setShowEarlierTurns] = useState(false);
  const [loadingCmdId, setLoadingCmdId] = useState<string | null>(null);
  const [busyControl, setBusyControl] = useState<string | null>(null);
  const [controlError, setControlError] = useState<string | null>(null);
  const [dmDraft, setDmDraft] = useState("");
  const [dmSending, setDmSending] = useState(false);
  const [dmError, setDmError] = useState<string | null>(null);

  const transcriptScrollRef = useRef<HTMLDivElement | null>(null);
  const dmScrollRef = useRef<HTMLDivElement | null>(null);
  const didInitialScrollRef = useRef(false);

  useEffect(() => {
    const cleanA = attachScrollReveal(transcriptScrollRef.current);
    const cleanB = attachScrollReveal(dmScrollRef.current);
    return () => {
      cleanA();
      cleanB();
    };
  }, []);

  // Reset fold, draft, and error state when switching between agents in focus mode
  useEffect(() => {
    setShowEarlierTurns(false);
    setDmDraft("");
    setControlError(null);
    setDmError(null);
    didInitialScrollRef.current = false;
  }, [agent.name]);

  const effectiveSteps = useMemo(() => {
    const base = transcript ?? agent.recent_steps;
    const map = new Map<string, AgentStepView>();
    for (const s of base) {
      map.set(s.cmd_id ? `cmd:${s.cmd_id}` : `id:${s.id}`, s);
    }
    for (const s of agent.recent_steps) {
      const key = s.cmd_id ? `cmd:${s.cmd_id}` : `id:${s.id}`;
      const existing = map.get(key);
      map.set(key, existing ? { ...existing, ...s } : s);
    }
    return Array.from(map.values()).sort((a, b) => a.id - b.id);
  }, [transcript, agent.recent_steps]);

  const turnGroups = useMemo(
    () => groupStepsByTurn(effectiveSteps),
    [effectiveSteps],
  );

  const earlierGroups =
    turnGroups.length > 1 ? turnGroups.slice(0, -1) : [];
  const latestGroup =
    turnGroups.length > 0 ? turnGroups[turnGroups.length - 1] : null;

  // Scroll transcript to bottom initially
  useLayoutEffect(() => {
    const el = transcriptScrollRef.current;
    if (!el) return;
    if (!didInitialScrollRef.current && effectiveSteps.length > 0) {
      el.scrollTop = el.scrollHeight;
      didInitialScrollRef.current = true;
    }
  }, [effectiveSteps.length, agent.name]);

  const isWorking = agent.state === "working";
  const isPaused = agent.state === "paused";
  const isFailed = agent.state === "failed";
  const spendInfo = formatAgentSpend(agent.spend);
  const providerLabel = formatProviderLabel(agent.provider_route);

  const runControl = async (key: string, fn: () => Promise<void>) => {
    setBusyControl(key);
    setControlError(null);
    try {
      await fn();
    } catch (err) {
      setControlError(err instanceof Error ? err.message : "Action failed.");
    } finally {
      setBusyControl(null);
    }
  };

  const handleLoadFull = async (cmdId: string) => {
    setLoadingCmdId(cmdId);
    try {
      await onLoadFullOutput(agent.name, cmdId);
    } finally {
      setLoadingCmdId(null);
    }
  };

  const submitDm = async () => {
    const trimmed = dmDraft.trim();
    if (!trimmed || dmSending || stopping || isFailed || sessionPaused) return;
    setDmSending(true);
    setDmError(null);
    try {
      await onSendDM(agent.name, trimmed);
      setDmDraft("");
      window.requestAnimationFrame(() => {
        if (dmScrollRef.current) {
          dmScrollRef.current.scrollTop = dmScrollRef.current.scrollHeight;
        }
      });
    } catch (err) {
      setDmError(
        err instanceof Error ? err.message : "Could not send message.",
      );
    } finally {
      setDmSending(false);
    }
  };

  const handleFormSubmit = (e: FormEvent) => {
    e.preventDefault();
    void submitDm();
  };

  const canSendDm =
    !isFailed && !sessionPaused && !stopping && !dmSending && dmDraft.trim().length > 0;

  const renderStep = (step: AgentStepView) => {
    const isRunningCmd =
      isWorking && step.step_kind === "command" && step.ended_at === null;
    const outputText = isRunningCmd
      ? liveOutput || step.output_preview
      : step.output_preview;
    const progress = isRunningCmd ? extractProgressPercent(outputText) : null;
    const stepTime = formatTime(step.started_at);

    if (step.step_kind === "notice") {
      return (
        <li key={step.id} className="transcript-step-notice">
          <span className="mono step-time">{stepTime}</span>
          <span>
            {step.description || step.output_preview}
            {step.linked_post_id !== null && (
              <>
                {" "}
                <button
                  type="button"
                  className="btn-link"
                  onClick={() =>
                    step.linked_post_id !== null &&
                    onJumpToPost(step.linked_post_id)
                  }
                >
                  post {step.linked_post_id}
                </button>
              </>
            )}
          </span>
        </li>
      );
    }

    if (step.step_kind === "assistant") {
      return (
        <li key={step.id} className="transcript-step-col">
          <p className="mono step-time">
            {stepTime} · wrote
          </p>
          <p className="serif transcript-step-assistant">
            {step.output_preview || step.description}
          </p>
        </li>
      );
    }

    if (step.step_kind === "error") {
      return (
        <li key={step.id} className="transcript-step-col">
          <p
            className="mono"
            style={{ fontSize: 13, color: "var(--fail)", fontWeight: 600 }}
          >
            {stepTime} · error
          </p>
          <p style={{ fontSize: 15, color: "var(--fail)" }}>
            {step.description || step.output_preview}
          </p>
        </li>
      );
    }

    // Command step
    const runningElapsed = isRunningCmd
      ? formatDuration(step.started_at, nowMs, { includeSeconds: true })
      : null;

    return (
      <li key={step.id} className="transcript-step-col">
        <p style={{ fontSize: 13 }}>
          {isRunningCmd ? (
            <span
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: 6,
                color: "var(--amberink)",
                fontWeight: 600,
              }}
            >
              <StateMark state="working" size={8} />
              Running now{runningElapsed ? ` · ${runningElapsed}` : ""}
            </span>
          ) : (
            <span className="mono step-time">
              {stepTime}
              {step.exit_code !== null && step.exit_code !== 0
                ? ` · exit ${step.exit_code}`
                : ""}
            </span>
          )}
        </p>

        {step.description && (
          <h4 className="transcript-step-title">{step.description}</h4>
        )}

        {step.command && (
          <p className="mono transcript-step-cmd">$ {step.command}</p>
        )}

        {(outputText || progress !== null || step.output_truncated) && (
          <div className="transcript-step-out">
            {outputText && <pre className="mono">{outputText}</pre>}
            {progress !== null && (
              <div className="progress-row">
                <div className="progress-track" aria-hidden="true">
                  <div
                    className="progress-fill"
                    style={{ width: `${progress}%` }}
                  />
                </div>
                <span className="mono progress-pct">{progress}%</span>
              </div>
            )}
            {step.output_truncated && step.cmd_id && (
              <button
                type="button"
                className="load-full-btn"
                disabled={loadingCmdId === step.cmd_id}
                onClick={() => step.cmd_id && void handleLoadFull(step.cmd_id)}
              >
                {loadingCmdId === step.cmd_id
                  ? "Loading full output…"
                  : "Load full output"}
              </button>
            )}
          </div>
        )}

        {step.linked_post_id !== null && (
          <p style={{ fontSize: 13, color: "var(--ink3)" }}>
            Posted{" "}
            <button
              type="button"
              className="step-link"
              onClick={() =>
                step.linked_post_id !== null &&
                onJumpToPost(step.linked_post_id)
              }
            >
              #{step.linked_post_id}
            </button>
          </p>
        )}

        {step.linked_file_path && (
          <p style={{ fontSize: 13, color: "var(--ink3)" }}>
            Saved{" "}
            <button
              type="button"
              className="step-link"
              onClick={() =>
                step.linked_file_path &&
                onOpenSharedFile(step.linked_file_path)
              }
            >
              {step.linked_file_path}
              {step.linked_file_version ? `, v${step.linked_file_version}` : ""}
            </button>
          </p>
        )}
      </li>
    );
  };

  const hasUnsyncedLiveCmd =
    isWorking &&
    agent.current_activity_cmd &&
    !effectiveSteps.some(
      (s) =>
        s.step_kind === "command" &&
        s.ended_at === null &&
        s.command === agent.current_activity_cmd,
    );

  const earlierStart = formatTime(earlierGroups[0]?.startedAt);
  const earlierEnd = formatTime(
    earlierGroups[earlierGroups.length - 1]?.endedAt,
  );
  const earlierRangeLabel =
    earlierGroups.length === 1
      ? `Turn ${earlierGroups[0].turn}`
      : `Turns ${earlierGroups[0]?.turn} to ${earlierGroups[earlierGroups.length - 1]?.turn}`;

  return (
    <section
      id={`desk-${agent.name}-open`}
      className="desk-focus"
      aria-label={`${agent.name}'s desk, opened`}
    >
      {/* Top Focus Head */}
      <div className="desk-focus-head">
        <AgentPortrait name={agent.name} working={isWorking} size="focus" />

        <div className="desk-focus-meta">
          <h2 className="serif desk-name">{agent.name}</h2>
          <p style={{ fontSize: 14, color: "var(--ink2)" }}>
            {agent.display_name} · {providerLabel} · {agent.reasoning_effort}{" "}
            effort
          </p>
          <p className="desk-state-line" style={{ marginTop: 4 }}>
            <StateMark state={agent.state} size={10} />
            <b
              style={{
                fontWeight: 600,
                color: getStateLabelColor(agent.state),
              }}
            >
              {getStateLabel(agent.state)}
            </b>
            {agent.turn_number > 0 && ` · turn ${agent.turn_number}`}
            {agent.turn_started_at &&
              ` · since ${formatTime(agent.turn_started_at)}`}
            {" · "}
            <span
              style={{ color: "var(--ink)", fontWeight: 500 }}
              title={spendInfo.title}
            >
              {spendInfo.label}
            </span>{" "}
            spent
          </p>
          {controlError && <p className="form-error">{controlError}</p>}
        </div>

        <div className="desk-focus-actions">
          {isFailed ? (
            <button
              type="button"
              className="btn-quiet"
              disabled={!agent.container_alive || stopping || busyControl !== null}
              title={
                agent.container_alive
                  ? `Restart ${agent.name}`
                  : `Container exited. Run: board-harness restart ${agent.name}`
              }
              onClick={() =>
                void runControl("restart", () => onRestart(agent.name))
              }
            >
              <RestartIcon size={15} />
              {busyControl === "restart" ? "Restarting…" : "Restart"}
            </button>
          ) : (
            <>
              <button
                type="button"
                className="btn-quiet"
                aria-label={
                  isWorking
                    ? `Interrupt ${agent.name}`
                    : `Interrupt ${agent.name} (nothing running)`
                }
                disabled={!isWorking || stopping || busyControl !== null}
                onClick={() =>
                  void runControl("interrupt", () => onInterrupt(agent.name))
                }
              >
                <InterruptIcon size={15} />
                Interrupt
              </button>

              <button
                type="button"
                className="btn-quiet"
                aria-label={
                  isPaused ? `Unpause ${agent.name}` : `Pause ${agent.name}`
                }
                disabled={stopping || busyControl !== null}
                onClick={() =>
                  void runControl("pause", () =>
                    isPaused ? onUnpause(agent.name) : onPause(agent.name),
                  )
                }
              >
                {isPaused ? <PlayIcon size={15} /> : <PauseIcon size={15} />}
                {isPaused ? "Unpause" : "Pause"}
              </button>
            </>
          )}

          <button
            type="button"
            className="btn-link"
            style={{ height: 36, padding: "0 6px 0 12px" }}
            onClick={onBackToRow}
          >
            <BackToRowIcon size={15} />
            Back to the row
          </button>
        </div>
      </div>

      {/* Two columns: Transcript (left) + Direct conversation (right) */}
      <div className="desk-focus-columns">
        {/* Left: Full Transcript */}
        <div className="transcript-col">
          <div className="transcript-head">
            <h3 className="desk-section-title">Transcript</h3>
            <span style={{ fontSize: 13, color: "var(--ink3)" }}>
              everything {agent.name} writes and runs, as it happens
            </span>
          </div>

          <div className="transcript-body-wrap">
            {earlierGroups.length > 0 && (
              <button
                type="button"
                className="transcript-fold-bar"
                aria-expanded={showEarlierTurns}
                onClick={() => setShowEarlierTurns((v) => !v)}
              >
                {showEarlierTurns ? (
                  <ChevronDownIcon size={14} />
                ) : (
                  <ChevronUpIcon size={14} />
                )}
                {earlierRangeLabel}
                {earlierStart && earlierEnd
                  ? `, ${earlierStart} to ${earlierEnd}`
                  : ""}
              </button>
            )}

            <div ref={transcriptScrollRef} className="transcript-scroll">
              <div className="transcript-turns">
                {transcriptLoading && effectiveSteps.length === 0 && (
                  <p className="empty-quiet">Loading transcript…</p>
                )}

                {!transcriptLoading &&
                  effectiveSteps.length === 0 &&
                  !hasUnsyncedLiveCmd && (
                    <p className="empty-quiet">
                      No transcript activity recorded yet.
                    </p>
                  )}

                {showEarlierTurns &&
                  earlierGroups.map((group) => (
                    <div key={group.turn}>
                      <p className="transcript-turn-heading">
                        Turn {group.turn}
                        {group.steps.length > 1 && group.startedAt && (
                          <span className="transcript-turn-since">
                            {" "}· {formatTime(group.startedAt)}
                          </span>
                        )}
                      </p>
                      <ol className="transcript-steps">
                        {group.steps.map(renderStep)}
                      </ol>
                    </div>
                  ))}

                {latestGroup && (
                  <div>
                    <p className="transcript-turn-heading">
                      Turn {latestGroup.turn}{" "}
                      {latestGroup.startedAt && (
                        <span className="transcript-turn-since">
                          · since {formatTime(latestGroup.startedAt)}
                        </span>
                      )}
                    </p>
                    <ol className="transcript-steps">
                      {latestGroup.steps.map(renderStep)}
                    </ol>
                  </div>
                )}

                {hasUnsyncedLiveCmd && (
                  <div>
                    <ol className="transcript-steps">
                      <li className="transcript-step-col">
                        <p style={{ fontSize: 13 }}>
                          <span
                            style={{
                              display: "inline-flex",
                              alignItems: "center",
                              gap: 6,
                              color: "var(--amberink)",
                              fontWeight: 600,
                            }}
                          >
                            <StateMark state="working" size={8} />
                            Running now
                            {agent.current_activity_started_at
                              ? ` · ${formatDuration(agent.current_activity_started_at, nowMs, { includeSeconds: true })}`
                              : ""}
                          </span>
                        </p>
                        {agent.current_activity_desc && (
                          <h4 className="transcript-step-title">
                            {agent.current_activity_desc}
                          </h4>
                        )}
                        <p className="mono transcript-step-cmd">
                          $ {agent.current_activity_cmd}
                        </p>
                        {liveOutput && (
                          <div className="transcript-step-out">
                            <pre className="mono">{liveOutput}</pre>
                          </div>
                        )}
                      </li>
                    </ol>
                  </div>
                )}

                {isFailed && (
                  <div className="failure-banner" role="status">
                    <span className="failure-banner-icon">
                      <StateMark state="failed" size={10} />
                    </span>
                    <p>
                      <span className="failure-banner-lead">
                        Failed
                        {agent.last_failed_at
                          ? ` at ${formatTime(agent.last_failed_at)}.`
                          : "."}
                      </span>{" "}
                      {agent.last_failure_reason || "Agent stopped unexpectedly."}
                    </p>
                    {!agent.container_alive && (
                      <>
                        <span className="failure-banner-icon">
                          <RestartIcon size={14} />
                        </span>
                        <p className="failure-banner-sub">
                          Container exited. Run{" "}
                          <code className="mono failure-cli-hint">
                            board-harness restart {agent.name}
                          </code>
                          .
                        </p>
                      </>
                    )}
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>

        {/* Right: "<name> and you" replies & direct messages */}
        <aside className="dm-aside" aria-label={`${agent.name} and you`}>
          <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
            <h3 className="desk-section-title">{agent.name} and you</h3>
            <p style={{ fontSize: 13, color: "var(--ink3)" }}>
              Replies that end its turns, and your direct messages. Never on the
              board.
            </p>
          </div>

          <div ref={dmScrollRef} className="dm-thread-scroll">
            {agent.direct_messages.length === 0 ? (
              <p className="empty-quiet">No direct messages or replies yet.</p>
            ) : (
              agent.direct_messages.map((dm) => {
                const time = formatTime(dm.created_at);
                if (dm.direction === "agent_to_user") {
                  return (
                    <figure key={dm.id} className="reply-figure">
                      <figcaption className="reply-caption">
                        {agent.name} to you · {time}
                      </figcaption>
                      <blockquote className="serif reply-quote">
                        {dm.body}
                      </blockquote>
                    </figure>
                  );
                }
                return (
                  <figure key={dm.id} className="reply-figure">
                    <figcaption className="reply-caption">
                      you to {agent.name} · {time}
                      {!dm.delivered && isWorking ? " · queued" : ""}
                    </figcaption>
                    <div className="dm-user-bubble">{dm.body}</div>
                  </figure>
                );
              })
            )}
          </div>

          <form className="dm-focus-form" onSubmit={handleFormSubmit}>
            <label
              htmlFor={`dm-${agent.name}-focus`}
              className="desk-section-title"
            >
              Message {agent.name} directly
            </label>
            <div
              className={`msg-tray msg-tray-dm${isFailed || sessionPaused || stopping ? " is-disabled" : ""}`}
            >
              <RichMessageField
                id={`dm-${agent.name}-focus`}
                value={dmDraft}
                onChange={setDmDraft}
                onSubmit={() => void submitDm()}
                placeholder={`Message ${agent.name} directly`}
                disabled={isFailed || sessionPaused || stopping || dmSending}
                minRows={1}
                validMentions={agentNames}
              />
              <span className="msg-key-wrap">
                <button
                  type="submit"
                  className={`msg-key msg-key-icon${canSendDm ? " is-raised" : ""}`}
                  aria-label={`Send to ${agent.name}`}
                  aria-disabled={!canSendDm}
                >
                  <ReturnKeyIcon size={18} />
                </button>
                <span className="msg-key-tooltip" role="tooltip">
                  Send to {agent.name}
                  <kbd className="msg-key-kbd">Return</kbd>
                </span>
              </span>
            </div>
            {dmError && <p className="form-error">{dmError}</p>}
            <p className="dm-hint">
              {getFocusDmHint(agent.name, agent.state, sessionPaused)}
            </p>
          </form>
        </aside>
      </div>
    </section>
  );
}
