import type { NotificationEvent } from "./types";
import { NOTIFICATION_KINDS } from "./types";

export interface SSEHandlers {
  /** Initial snapshot event cursor (`snapshot.last_event_id`) to replay events between snapshot and stream connect. */
  initialLastEventId?: number | null;
  onDelta: (eventType: string, payload: unknown, eventId: string | null) => void;
  onNotification: (event: NotificationEvent, eventId: string | null) => void;
  onResyncRequired: () => void;
  onAuthError?: (status: number, detail: string) => void;
  onConnectionChange?: (status: "connecting" | "open" | "reconnecting") => void;
}

/**
 * Exhaustive list of named SSE event types the server may emit on `/api/events`.
 * Native `EventSource` only invokes `onmessage` for unnamed (`message`) frames,
 * so registering listeners for all domain event names ensures zero missed deltas.
 */
const NAMED_DOMAIN_EVENTS = [
  "snapshot",
  "session",
  "session_state",
  "session_updated",
  "session_status",
  "session_stopping",
  "post",
  "post_created",
  "board_post",
  "dm",
  "dm_created",
  "direct_message",
  "reply",
  "turn_reply",
  "agent",
  "agent_updated",
  "agent_state",
  "agent_activity",
  "agent_event",
  "agent_wake",
  "agent_failed",
  "agent_restarted",
  "wake",
  "step",
  "agent_step",
  "step_started",
  "step_ended",
  "step_created",
  "step_updated",
  "command_start",
  "command_end",
  "command_output",
  "stdout",
  "spend",
  "spend_update",
  "spend_updated",
  "usage",
  "shared",
  "shared_change",
  "shared_updated",
  "shared_changed",
  "shared_event",
  "shared_version",
  "shared_files",
] as const;

function safeParseJson(raw: string): unknown {
  if (!raw) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return raw;
  }
}

function isValidNotificationEvent(value: unknown): value is NotificationEvent {
  if (!value || typeof value !== "object") return false;
  const rec = value as Record<string, unknown>;
  return (
    typeof rec.kind === "string" &&
    NOTIFICATION_KINDS.has(rec.kind as NotificationEvent["kind"]) &&
    typeof rec.title === "string" &&
    typeof rec.body === "string"
  );
}

async function readErrorDetail(resp: Response): Promise<string> {
  try {
    const text = await resp.text();
    if (!text) return resp.statusText || `HTTP ${resp.status}`;
    const parsed: unknown = JSON.parse(text);
    if (parsed && typeof parsed === "object") {
      const rec = parsed as Record<string, unknown>;
      if (typeof rec.detail === "string") return rec.detail;
      if (typeof rec.message === "string") return rec.message;
      if (typeof rec.error === "string") return rec.error;
    }
    return text;
  } catch {
    return resp.statusText || `HTTP ${resp.status}`;
  }
}

function buildEventsUrl(lastEventId: string | null): string {
  if (lastEventId !== null && lastEventId !== "") {
    return `/api/events?last_event_id=${encodeURIComponent(lastEventId)}`;
  }
  return "/api/events";
}

const INITIAL_RECONNECT_DELAY_MS = 2000;
const MAX_RECONNECT_DELAY_MS = 10000;

export function subscribeSessionEvents(handlers: SSEHandlers): () => void {
  let closed = false;
  let es: EventSource | null = null;
  let hasOpenedOnce = false;
  let hadErrorSinceOpen = false;
  let lastSeenEventId: string | null =
    handlers.initialLastEventId !== undefined &&
    handlers.initialLastEventId !== null &&
    Number.isFinite(handlers.initialLastEventId)
      ? String(handlers.initialLastEventId)
      : null;
  let probeInFlight = false;
  let reprobeAfterCurrent = false;
  let probeController: AbortController | null = null;
  let reconnectTimer: number | null = null;
  let reconnectDelayMs = INITIAL_RECONNECT_DELAY_MS;
  const seenNotificationIds = new Set<string>();

  const trackEventId = (eventId: string | null) => {
    if (!eventId) return;
    const nextNum = Number.parseInt(eventId, 10);
    const curNum =
      lastSeenEventId !== null ? Number.parseInt(lastSeenEventId, 10) : NaN;
    if (Number.isFinite(nextNum)) {
      if (!Number.isFinite(curNum) || nextNum >= curNum) {
        lastSeenEventId = String(nextNum);
      }
    } else {
      lastSeenEventId = eventId;
    }
  };

  const clearReconnectTimer = () => {
    if (reconnectTimer !== null) {
      window.clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
  };

  const detachCurrentSource = () => {
    if (!es) return;
    es.removeEventListener("open", handleOpen);
    es.removeEventListener("error", handleError);
    es.removeEventListener("resync_required", handleResync);
    es.removeEventListener("notification", handleNotification as EventListener);
    es.removeEventListener("message", handleGenericMessage as EventListener);
    for (const [name, listener] of namedListeners) {
      es.removeEventListener(name, listener);
    }
    es.close();
    es = null;
  };

  const scheduleReconnect = () => {
    if (closed || reconnectTimer !== null) return;
    const delay = reconnectDelayMs;
    reconnectDelayMs = Math.min(MAX_RECONNECT_DELAY_MS, reconnectDelayMs * 2);
    reconnectTimer = window.setTimeout(() => {
      reconnectTimer = null;
      if (!closed) {
        connect();
      }
    }, delay);
  };

  const probeAuthStatus = async () => {
    if (closed) return;
    if (probeInFlight) {
      reprobeAfterCurrent = true;
      return;
    }
    probeInFlight = true;
    reprobeAfterCurrent = false;
    const controller = new AbortController();
    probeController = controller;

    try {
      const resp = await fetch("/api/snapshot", {
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
        headers: { Accept: "application/json" },
        signal: controller.signal,
      });
      if (closed) return;

      if (resp.status === 401 || resp.status === 403) {
        const detail = await readErrorDetail(resp);
        closed = true;
        clearReconnectTimer();
        detachCurrentSource();
        handlers.onAuthError?.(resp.status, detail);
        return;
      }

      if (resp.ok) {
        reconnectDelayMs = INITIAL_RECONNECT_DELAY_MS;
        if (!es || es.readyState === EventSource.CLOSED) {
          connect();
          handlers.onResyncRequired();
        }
        return;
      }

      // Transient 5xx or non-auth failure: if EventSource permanently closed, retry with backoff.
      if (!es || es.readyState === EventSource.CLOSED) {
        scheduleReconnect();
      }
    } catch {
      if (closed) return;
      // Network error (e.g. server stopped or Mac asleep). If EventSource closed, retry with backoff.
      if (!es || es.readyState === EventSource.CLOSED) {
        scheduleReconnect();
      }
    } finally {
      if (probeController === controller) {
        probeController = null;
      }
      probeInFlight = false;
      if (!closed && reprobeAfterCurrent) {
        reprobeAfterCurrent = false;
        void probeAuthStatus();
      }
    }
  };

  const handleOpen = () => {
    if (closed) return;
    reconnectDelayMs = INITIAL_RECONNECT_DELAY_MS;
    clearReconnectTimer();
    handlers.onConnectionChange?.("open");
    if (hasOpenedOnce && hadErrorSinceOpen) {
      // After a network hiccup or Mac sleep/wake reconnect, resync snapshot if needed.
      hadErrorSinceOpen = false;
      handlers.onResyncRequired();
    } else if (hadErrorSinceOpen) {
      hadErrorSinceOpen = false;
    }
    hasOpenedOnce = true;
  };

  const handleError = () => {
    if (closed) return;
    hadErrorSinceOpen = true;
    handlers.onConnectionChange?.("reconnecting");
    // EventSource does not expose HTTP status codes and transitions to CLOSED on 401/403.
    // Probe an authenticated endpoint immediately so stale tabs after stop/resume prompt to re-auth.
    void probeAuthStatus();
  };

  const handleResync = () => {
    if (closed) return;
    handlers.onResyncRequired();
  };

  const handleNotification = (ev: MessageEvent<string>) => {
    if (closed) return;
    const eventId = ev.lastEventId || null;
    trackEventId(eventId);
    if (eventId) {
      if (seenNotificationIds.has(eventId)) return;
      seenNotificationIds.add(eventId);
      if (seenNotificationIds.size > 500) {
        const first = seenNotificationIds.values().next().value;
        if (first !== undefined) seenNotificationIds.delete(first);
      }
    }
    const parsed = safeParseJson(ev.data);
    if (isValidNotificationEvent(parsed)) {
      handlers.onNotification(parsed, eventId);
    }
  };

  const makeDomainListener = (eventName: string) => (ev: MessageEvent<string>) => {
    if (closed) return;
    const parsed = safeParseJson(ev.data);
    const eventId = ev.lastEventId || null;
    trackEventId(eventId);
    handlers.onDelta(eventName, parsed, eventId);
  };

  const handleGenericMessage = (ev: MessageEvent<string>) => {
    if (closed) return;
    const parsed = safeParseJson(ev.data);
    const eventId = ev.lastEventId || null;
    trackEventId(eventId);
    if (parsed && typeof parsed === "object") {
      const rec = parsed as Record<string, unknown>;
      const embeddedType =
        typeof rec.event === "string"
          ? rec.event
          : typeof rec.type === "string"
            ? rec.type
            : null;
      if (embeddedType === "resync_required") {
        handlers.onResyncRequired();
        return;
      }
      if (embeddedType === "notification") {
        const inner = rec.payload ?? rec.data ?? rec;
        if (isValidNotificationEvent(inner)) {
          handlers.onNotification(inner, eventId);
        }
        return;
      }
      handlers.onDelta(embeddedType ?? "message", parsed, eventId);
      return;
    }
    handlers.onDelta("message", parsed, eventId);
  };

  const namedListeners: Array<[string, EventListener]> = NAMED_DOMAIN_EVENTS.map(
    (name) => [name, makeDomainListener(name) as EventListener],
  );

  const connect = () => {
    if (closed) return;
    detachCurrentSource();
    const source = new EventSource(buildEventsUrl(lastSeenEventId));
    es = source;
    source.addEventListener("open", handleOpen);
    source.addEventListener("error", handleError);
    source.addEventListener("resync_required", handleResync);
    source.addEventListener("notification", handleNotification as EventListener);
    source.addEventListener("message", handleGenericMessage as EventListener);
    for (const [name, listener] of namedListeners) {
      source.addEventListener(name, listener);
    }
  };

  handlers.onConnectionChange?.("connecting");
  connect();

  return () => {
    closed = true;
    clearReconnectTimer();
    probeController?.abort();
    probeController = null;
    detachCurrentSource();
  };
}
