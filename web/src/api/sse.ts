import type { NotificationEvent } from "./types";
import { NOTIFICATION_KINDS } from "./types";

export interface SSEHandlers {
  onDelta: (eventType: string, payload: unknown, eventId: string | null) => void;
  onNotification: (event: NotificationEvent, eventId: string | null) => void;
  onResyncRequired: () => void;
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

export function subscribeSessionEvents(handlers: SSEHandlers): () => void {
  const es = new EventSource("/api/events");
  let hasOpenedOnce = false;
  let hadErrorSinceOpen = false;
  const seenNotificationIds = new Set<string>();

  handlers.onConnectionChange?.("connecting");

  const handleOpen = () => {
    handlers.onConnectionChange?.("open");
    if (hasOpenedOnce && hadErrorSinceOpen) {
      // After a network hiccup or Mac sleep/wake reconnect, resync snapshot if needed.
      hadErrorSinceOpen = false;
      handlers.onResyncRequired();
    }
    hasOpenedOnce = true;
  };

  const handleError = () => {
    hadErrorSinceOpen = true;
    handlers.onConnectionChange?.("reconnecting");
  };

  const handleResync = () => {
    handlers.onResyncRequired();
  };

  const handleNotification = (ev: MessageEvent<string>) => {
    const eventId = ev.lastEventId || null;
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
    const parsed = safeParseJson(ev.data);
    const eventId = ev.lastEventId || null;
    handlers.onDelta(eventName, parsed, eventId);
  };

  const handleGenericMessage = (ev: MessageEvent<string>) => {
    const parsed = safeParseJson(ev.data);
    const eventId = ev.lastEventId || null;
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

  es.addEventListener("open", handleOpen);
  es.addEventListener("error", handleError);
  es.addEventListener("resync_required", handleResync);
  es.addEventListener("notification", handleNotification as EventListener);
  es.addEventListener("message", handleGenericMessage as EventListener);

  const namedListeners: Array<[string, EventListener]> = [];
  for (const name of NAMED_DOMAIN_EVENTS) {
    const listener = makeDomainListener(name) as EventListener;
    es.addEventListener(name, listener);
    namedListeners.push([name, listener]);
  }

  return () => {
    es.removeEventListener("open", handleOpen);
    es.removeEventListener("error", handleError);
    es.removeEventListener("resync_required", handleResync);
    es.removeEventListener("notification", handleNotification as EventListener);
    es.removeEventListener("message", handleGenericMessage as EventListener);
    for (const [name, listener] of namedListeners) {
      es.removeEventListener(name, listener);
    }
    es.close();
  };
}
