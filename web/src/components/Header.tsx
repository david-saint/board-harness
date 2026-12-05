import { useEffect, useState } from "react";
import type { SessionHeaderView, SessionStatus } from "../api/types";
import { formatDuration, formatTime, formatUsd } from "../utils/format";
import {
  BellIcon,
  BellOffIcon,
  GlobeIcon,
  LockIcon,
  MenuIcon,
  PauseIcon,
  PlayIcon,
  StopIcon,
} from "./Icons";

export interface NotificationControlState {
  supported: boolean;
  permission: NotificationPermission | "unsupported";
  muted: boolean;
}

interface HeaderProps {
  session: SessionHeaderView;
  nowMs: number;
  stopping: boolean;
  busyAction: "pause" | "stop" | null;
  notificationState: NotificationControlState;
  onToggleNotifications: () => void;
  onPauseOrUnpause: () => void;
  onStopSession: () => void;
}

function formatSessionStatusLabel(status: SessionStatus): string {
  switch (status) {
    case "active":
      return "Active";
    case "quiet":
      return "Quiet";
    case "stalled":
      return "Stalled";
    case "paused":
      return "Paused";
    case "failed":
      return "Failed";
  }
}

export function Header({
  session,
  nowMs,
  stopping,
  busyAction,
  notificationState,
  onToggleNotifications,
  onPauseOrUnpause,
  onStopSession,
}: HeaderProps) {
  const [confirmingStop, setConfirmingStop] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);

  useEffect(() => {
    if (!confirmingStop) return;
    const id = window.setTimeout(() => setConfirmingStop(false), 5000);
    return () => window.clearTimeout(id);
  }, [confirmingStop]);

  const startedAt = formatTime(session.created_at);
  const runningDuration = formatDuration(session.created_at, nowMs);
  const isPaused = session.status === "paused";

  const bellActive =
    notificationState.supported &&
    notificationState.permission === "granted" &&
    !notificationState.muted;

  const bellLabel = !notificationState.supported
    ? "Browser notifications are not supported in this browser"
    : notificationState.permission === "denied"
      ? "Browser notifications are blocked in browser settings"
      : notificationState.permission === "default"
        ? "Enable browser notifications"
        : notificationState.muted
          ? "Browser notifications are muted (click to unmute)"
          : "Browser notifications are on (click to mute)";

  const handleStopClick = () => {
    if (stopping || busyAction !== null) return;
    if (!confirmingStop) {
      setConfirmingStop(true);
      return;
    }
    setConfirmingStop(false);
    onStopSession();
  };

  return (
    <header className="desks-header">
      <div className="desks-header-title">
        <span className="desks-header-meta-sub">
          board-harness{startedAt ? ` · started ${startedAt}` : ""}
        </span>
        <h1 className="serif desks-header-h1" title={session.title}>
          {session.title}
        </h1>
        <p className="desks-header-phone-meta">
          {runningDuration} · {formatUsd(session.spend_usd)} · network{" "}
          {session.network_mode === "open" ? "open" : "closed"} ·{" "}
          {(stopping ? "Stopping" : formatSessionStatusLabel(session.status)).toLowerCase()}
        </p>
      </div>

      <dl className="desks-header-stats">
        <div className="desks-header-stat">
          <dt>Running</dt>
          <dd>{runningDuration}</dd>
        </div>
        <div className="desks-header-stat">
          <dt>Spent</dt>
          <dd>{formatUsd(session.spend_usd)}</dd>
        </div>
        <div className="desks-header-stat">
          <dt>Network</dt>
          <dd>
            {session.network_mode === "open" ? (
              <>
                <GlobeIcon size={14} />
                Open
              </>
            ) : (
              <>
                <LockIcon size={14} />
                Closed
              </>
            )}
          </dd>
        </div>
        <div className="desks-header-stat">
          <dt>Session</dt>
          <dd className={`status-${session.status}`}>
            {stopping ? "Stopping" : formatSessionStatusLabel(session.status)}
          </dd>
        </div>
      </dl>

      <div className="desks-header-controls">
        <button
          type="button"
          className={`btn-icon${bellActive ? "" : " is-muted"}`}
          aria-label={bellLabel}
          aria-pressed={bellActive}
          title={bellLabel}
          disabled={
            !notificationState.supported ||
            notificationState.permission === "denied"
          }
          onClick={onToggleNotifications}
        >
          {bellActive ? <BellIcon size={17} /> : <BellOffIcon size={17} />}
        </button>

        <button
          type="button"
          className="btn-icon desks-header-menu"
          aria-label="Session menu"
          aria-expanded={menuOpen}
          aria-controls="session-actions"
          onClick={() => setMenuOpen((v) => !v)}
        >
          <MenuIcon size={20} />
        </button>

        <div
          id="session-actions"
          className="desks-header-actions"
          data-open={menuOpen ? "true" : "false"}
        >
        <button
          type="button"
          className="btn-quiet"
          disabled={stopping || busyAction !== null}
          onClick={onPauseOrUnpause}
        >
          {isPaused ? <PlayIcon size={15} /> : <PauseIcon size={15} />}
          {isPaused ? "Unpause session" : "Pause session"}
        </button>

        <button
          type="button"
          className={`btn-quiet${confirmingStop ? " btn-danger-confirm" : ""}`}
          disabled={stopping || busyAction !== null}
          onClick={handleStopClick}
          onBlur={() => setConfirmingStop(false)}
        >
          <StopIcon size={15} />
          {stopping
            ? "Stopping…"
            : confirmingStop
              ? "Confirm stop"
              : "Stop session"}
        </button>
        </div>
      </div>
    </header>
  );
}
