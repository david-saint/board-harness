import { useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import { createPortal } from "react-dom";
import type { AgentStepView, AgentView, PublicAgentState } from "../api/types";
import {
  extractProgressPercent,
  formatAgentSpend,
  formatDuration,
  formatTime,
} from "../utils/format";
import { attachScrollReveal } from "../utils/scrollReveal";
import { AgentPortrait } from "./AgentPortrait";
import {
  ChevronDownIcon,
  ChevronRightIcon,
  ChevronUpIcon,
  InterruptIcon,
  OpenDeskIcon,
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

interface DeskPanelProps {
  agent: AgentView;
  agentNames: string[];
  liveOutput: string;
  nowMs: number;
  stopping: boolean;
  sessionPaused: boolean;
  onInterrupt: (name: string) => Promise<void>;
  onPause: (name: string) => Promise<void>;
  onUnpause: (name: string) => Promise<void>;
  onRestart: (name: string) => Promise<void>;
  onSendDM: (name: string, body: string) => Promise<void>;
  onLoadFullOutput: (name: string, cmdId: string) => Promise<void>;
  onOpenDesk: (name: string) => void;
  onJumpToPost: (postId: number) => void;
  onOpenSharedFile: (path: string) => void;
  /** Phone: render the message box into this dock (fixed under the cards) instead of inline. */
  dockTarget?: HTMLElement | null;
}

export function getDmHint(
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
      return `Only ${name} sees this. Mid-turn, so it reads it at its next step.`;
    case "idle":
      return `Only ${name} sees this. It wakes ${name}.`;
    case "paused":
      return `Only ${name} sees this. Runs one turn without unpausing it from the board.`;
  }
}

export function summarizeStep(step: AgentStepView): string {
  if (step.description.trim()) return step.description.trim();
  if (step.step_kind === "assistant") {
    const snippet = step.output_preview.trim().replace(/\s+/g, " ");
    if (!snippet) return "Wrote a note";
    const clipped = snippet.length > 78 ? `${snippet.slice(0, 77)}…` : snippet;
    return `“${clipped}”`;
  }
  if (step.command.trim()) return step.command.trim();
  return step.step_kind === "error" ? "Error" : "Step";
}

export function formatRepliesCountLabel(
  repliesCount: number,
  userDmsCount: number,
): string {
  if (repliesCount === 0 && userDmsCount === 0) return "Conversation";
  const parts: string[] = [];
  if (repliesCount > 0) {
    parts.push(repliesCount === 1 ? "1 reply" : `${repliesCount} replies`);
  }
  if (userDmsCount > 0) {
    parts.push(
      userDmsCount === 1
        ? "1 message from you"
        : `${userDmsCount} messages from you`,
    );
  }
  return parts.join(", ");
}

export function DeskPanel({
  agent,
  agentNames,
  liveOutput,
  nowMs,
  stopping,
  sessionPaused,
  onInterrupt,
  onPause,
  onUnpause,
  onRestart,
  onSendDM,
  onLoadFullOutput,
  onOpenDesk,
  onJumpToPost,
  onOpenSharedFile,
  dockTarget = null,
}: DeskPanelProps) {
  const [expandedStepIds, setExpandedStepIds] = useState<Set<number>>(
    () => new Set(),
  );
  const [loadingCmdId, setLoadingCmdId] = useState<string | null>(null);
  const [busyControl, setBusyControl] = useState<string | null>(null);
  const [controlError, setControlError] = useState<string | null>(null);
  const [dmDraft, setDmDraft] = useState("");
  const [dmSending, setDmSending] = useState(false);
  const [dmError, setDmError] = useState<string | null>(null);

  const scrollRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => attachScrollReveal(scrollRef.current), []);

  const spendInfo = formatAgentSpend(agent.spend);
  const isWorking = agent.state === "working";
  const isPaused = agent.state === "paused";
  const isFailed = agent.state === "failed";

  // Separate running command step from completed steps
  const { runningStep, previousSteps } = useMemo(() => {
    let active: AgentStepView | null = null;
    const completed: AgentStepView[] = [];
    for (const step of agent.recent_steps) {
      if (step.step_kind === "command" && step.ended_at === null) {
        active = step;
      } else {
        completed.push(step);
      }
    }
    // Newest first, top 3
    completed.sort((a, b) => b.id - a.id);
    return {
      runningStep: active,
      previousSteps: completed.slice(0, 3),
    };
  }, [agent.recent_steps]);

  const { latestReply, repliesCount, userDmsCount } = useMemo(() => {
    const replies = agent.direct_messages.filter(
      (m) => m.direction === "agent_to_user",
    );
    const userDms = agent.direct_messages.filter(
      (m) => m.direction === "user_to_agent",
    );
    return {
      latestReply: replies.length > 0 ? replies[replies.length - 1] : null,
      repliesCount: replies.length,
      userDmsCount: userDms.length,
    };
  }, [agent.direct_messages]);

  const effectiveLiveOutput = liveOutput || runningStep?.output_preview || "";
  const liveProgress = isWorking
    ? extractProgressPercent(effectiveLiveOutput)
    : null;

  const sinceIso = isWorking
    ? agent.current_activity_started_at ?? agent.turn_started_at
    : isFailed
      ? agent.last_failed_at
      : previousSteps[0]?.ended_at ?? agent.turn_started_at;

  const nowDuration = sinceIso
    ? formatDuration(sinceIso, nowMs, { includeSeconds: isWorking })
    : null;

  const nowHeadline = (() => {
    if (isWorking) {
      return (
        agent.current_activity_desc ||
        runningStep?.description ||
        (agent.current_activity_cmd
          ? "Running command"
          : `Working on turn ${Math.max(1, agent.turn_number)}`)
      );
    }
    if (isPaused) {
      return `Paused. Board posts and mentions won’t wake ${agent.name}.`;
    }
    if (isFailed) {
      return agent.last_failure_reason
        ? `Failed: ${agent.last_failure_reason}`
        : `${agent.name} has failed.`;
    }
    if (previousSteps[0]) {
      return `Idle. Last did: ${summarizeStep(previousSteps[0])}`;
    }
    return `Idle. Waiting for a mention, post, or message.`;
  })();

  const activeCmd = agent.current_activity_cmd || runningStep?.command || null;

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

  const toggleStep = (stepId: number) => {
    setExpandedStepIds((prev) => {
      const next = new Set(prev);
      if (next.has(stepId)) next.delete(stepId);
      else next.add(stepId);
      return next;
    });
  };

  const handleLoadFull = async (cmdId: string) => {
    setLoadingCmdId(cmdId);
    try {
      await onLoadFullOutput(agent.name, cmdId);
    } finally {
      setLoadingCmdId(null);
    }
  };

  const sendDm = async () => {
    const trimmed = dmDraft.trim();
    if (!trimmed || dmSending || stopping || isFailed || sessionPaused) return;
    setDmSending(true);
    setDmError(null);
    try {
      await onSendDM(agent.name, trimmed);
      setDmDraft("");
    } catch (err) {
      setDmError(
        err instanceof Error ? err.message : "Could not send message.",
      );
    } finally {
      setDmSending(false);
    }
  };

  const handleDmSubmit = (e: FormEvent) => {
    e.preventDefault();
    void sendDm();
  };

  const canSendDm =
    !isFailed && !sessionPaused && !stopping && !dmSending && dmDraft.trim().length > 0;

  const stateSinceTime = isFailed
    ? formatTime(agent.last_failed_at)
    : formatTime(agent.turn_started_at ?? previousSteps[0]?.ended_at);

  const showFailureBanner = isFailed || Boolean(agent.last_failed_at);

  return (
    <section
      id={`desk-${agent.name}`}
      className="desks-panel desk-panel"
      aria-label={`${agent.name}'s desk`}
    >
      <div ref={scrollRef} className="desk-scroll">
        {/* 1. Head */}
        <div className="desk-head">
          <AgentPortrait name={agent.name} working={isWorking} size="row" />
          <div className="desk-head-info">
            <div className="desk-name-row">
              <h2 className="serif desk-name">{agent.name}</h2>
              <span className="desk-spend" title={spendInfo.title}>
                {spendInfo.label}
              </span>
            </div>

            <p className="desk-model-line">
              {agent.display_name} · {agent.reasoning_effort} effort
            </p>

            <p className="desk-state-line">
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
              {stateSinceTime && ` · since ${stateSinceTime}`}
            </p>

            <div className="desk-controls">
              {isFailed ? (
                <button
                  type="button"
                  className="btn-quiet"
                  aria-label={
                    agent.container_alive
                      ? `Restart ${agent.name}`
                      : `Restart ${agent.name} (container exited — run board-harness restart ${agent.name})`
                  }
                  title={
                    agent.container_alive
                      ? `Restart ${agent.name}`
                      : `Container exited. Run: board-harness restart ${agent.name}`
                  }
                  disabled={
                    !agent.container_alive || stopping || busyControl !== null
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
                      void runControl("interrupt", () =>
                        onInterrupt(agent.name),
                      )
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
                        isPaused
                          ? onUnpause(agent.name)
                          : onPause(agent.name),
                      )
                    }
                  >
                    {isPaused ? (
                      <PlayIcon size={15} />
                    ) : (
                      <PauseIcon size={15} />
                    )}
                    {isPaused ? "Unpause" : "Pause"}
                  </button>
                </>
              )}

              <button
                type="button"
                className="desk-open-link"
                onClick={() => onOpenDesk(agent.name)}
              >
                Open desk
                <OpenDeskIcon size={14} />
              </button>
            </div>

            {controlError && <p className="form-error">{controlError}</p>}
          </div>
        </div>

        {/* 2. Now */}
        <div className="desk-now">
          <p className={`desk-now-label state-${agent.state}`}>
            <StateMark state={agent.state} size={9} />
            Now
            {nowDuration && (
              <span className="desk-now-duration">· for {nowDuration}</span>
            )}
          </p>

          <p
            className={`serif desk-now-desc${!isWorking ? " is-muted" : ""}`}
          >
            {nowHeadline}
          </p>

          {isWorking && activeCmd && (
            <p className="mono desk-now-cmd">$ {activeCmd}</p>
          )}

          {isWorking && (effectiveLiveOutput || liveProgress !== null) && (
            <div className="desk-output-box">
              {effectiveLiveOutput && (
                <pre className="mono desk-output-pre">
                  {effectiveLiveOutput}
                </pre>
              )}
              {liveProgress !== null && (
                <div className="progress-row">
                  <div className="progress-track" aria-hidden="true">
                    <div
                      className="progress-fill"
                      style={{ width: `${liveProgress}%` }}
                    />
                  </div>
                  <span className="mono progress-pct">{liveProgress}%</span>
                </div>
              )}
            </div>
          )}

          {showFailureBanner && (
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

              {isFailed ? (
                <>
                  <span
                    className="failure-banner-icon"
                    style={{ color: "var(--ink2)" }}
                  >
                    <RestartIcon size={14} />
                  </span>
                  <p className="failure-banner-sub">
                    {agent.container_alive ? (
                      "Container is still running. Use Restart above to return it to idle."
                    ) : (
                      <>
                        Container exited. Run{" "}
                        <code className="mono failure-cli-hint">
                          board-harness restart {agent.name}
                        </code>{" "}
                        on your Mac to restart it.
                      </>
                    )}
                  </p>
                </>
              ) : agent.last_restarted_at ? (
                <>
                  <span
                    className="failure-banner-icon"
                    style={{ color: "var(--ink2)" }}
                  >
                    <RestartIcon size={14} />
                  </span>
                  <p className="failure-banner-sub">
                    You restarted it at {formatTime(agent.last_restarted_at)}.
                  </p>
                </>
              ) : null}
            </div>
          )}
        </div>

        {/* 3. Before this */}
        <div className="desk-section">
          <div className="desk-section-head">
            <h3 className="desk-section-title">Before this</h3>
            <button
              type="button"
              className="btn-link"
              onClick={() => onOpenDesk(agent.name)}
            >
              Full transcript
              <ChevronRightIcon size={14} />
            </button>
          </div>

          {previousSteps.length === 0 ? (
            <p className="empty-quiet">No completed steps yet.</p>
          ) : (
            <ul className="step-list">
              {previousSteps.map((step) => {
                const expanded = expandedStepIds.has(step.id);
                const hasFoldContent = Boolean(
                  step.command || step.output_preview,
                );
                return (
                  <li key={step.id} className="step-row-wrap">
                    <div className="step-row">
                      <span className="mono step-time">
                        {formatTime(step.started_at)}
                      </span>
                      <span className="step-desc">{summarizeStep(step)}</span>

                      {step.linked_post_id !== null ? (
                        <button
                          type="button"
                          className="step-link"
                          onClick={() =>
                            step.linked_post_id !== null &&
                            onJumpToPost(step.linked_post_id)
                          }
                        >
                          → #{step.linked_post_id}
                        </button>
                      ) : step.linked_file_path ? (
                        <button
                          type="button"
                          className="step-link"
                          onClick={() =>
                            step.linked_file_path &&
                            onOpenSharedFile(step.linked_file_path)
                          }
                        >
                          {step.linked_file_version
                            ? `saved v${step.linked_file_version}`
                            : "saved"}
                        </button>
                      ) : (
                        <span />
                      )}

                      {hasFoldContent ? (
                        <button
                          type="button"
                          className="step-fold-btn"
                          aria-expanded={expanded}
                          aria-label={
                            expanded
                              ? "Hide step details"
                              : step.step_kind === "assistant"
                                ? "Show all it wrote"
                                : "Show what it ran and the output"
                          }
                          onClick={() => toggleStep(step.id)}
                        >
                          {expanded ? (
                            <ChevronUpIcon size={15} />
                          ) : (
                            <ChevronDownIcon size={15} />
                          )}
                        </button>
                      ) : (
                        <span />
                      )}
                    </div>

                    {expanded && hasFoldContent && (
                      <div className="step-fold-body">
                        {step.command && (
                          <p className="mono transcript-step-cmd">
                            $ {step.command}
                          </p>
                        )}
                        {step.exit_code !== null && step.exit_code !== 0 && (
                          <p
                            className="mono"
                            style={{ fontSize: 12, color: "var(--fail)" }}
                          >
                            exit {step.exit_code}
                          </p>
                        )}
                        {step.output_preview && (
                          <pre className="mono desk-output-pre">
                            {step.output_preview}
                          </pre>
                        )}
                        {step.output_truncated && step.cmd_id && (
                          <button
                            type="button"
                            className="load-full-btn"
                            disabled={loadingCmdId === step.cmd_id}
                            onClick={() =>
                              step.cmd_id && void handleLoadFull(step.cmd_id)
                            }
                          >
                            {loadingCmdId === step.cmd_id
                              ? "Loading full output…"
                              : "Load full output"}
                          </button>
                        )}
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </div>

        {/* 4. To you + 5. Direct message box */}
        <div className="desk-bottom">
          <div className="desk-section-head">
            <h3 className="desk-section-title">To you</h3>
            <button
              type="button"
              className="btn-link"
              onClick={() => onOpenDesk(agent.name)}
            >
              {formatRepliesCountLabel(repliesCount, userDmsCount)}
              <ChevronRightIcon size={14} />
            </button>
          </div>

          {latestReply ? (
            <figure className="reply-figure">
              <figcaption className="reply-caption">
                {agent.name} to you · {formatTime(latestReply.created_at)}
              </figcaption>
              <blockquote className="serif reply-quote">
                {latestReply.body}
              </blockquote>
            </figure>
          ) : (
            <p className="empty-quiet">No replies to you yet.</p>
          )}

          {(() => { const dmForm = (
          <form className="dm-inline-form" onSubmit={handleDmSubmit}>
            <label htmlFor={`dm-${agent.name}`} className="sr">
              Message {agent.name} directly
            </label>
            <div
              className={`msg-tray msg-tray-dm${isFailed || sessionPaused || stopping ? " is-disabled" : ""}`}
            >
              <RichMessageField
                id={`dm-${agent.name}`}
                value={dmDraft}
                onChange={setDmDraft}
                onSubmit={() => void sendDm()}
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
              {getDmHint(agent.name, agent.state, sessionPaused)}
            </p>
          </form>
          ); return dockTarget ? createPortal(dmForm, dockTarget) : dmForm; })()}
        </div>
      </div>
    </section>
  );
}
