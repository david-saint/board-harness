import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  ApiError,
  createPost,
  exchangeAuthNonce,
  fetchAgentTranscript,
  fetchCommandOutput,
  fetchSnapshot,
  interruptAgent,
  onAuthError,
  pauseAgent,
  pauseSession,
  restartAgent,
  sendDirectMessage,
  stopSession,
  unpauseAgent,
  unpauseSession,
} from "./api/client";
import { subscribeSessionEvents } from "./api/sse";
import type { AgentView, NotificationEvent } from "./api/types";
import { BoardPanel } from "./components/BoardPanel";
import { DeskFocusView } from "./components/DeskFocusView";
import { DeskPanel, summarizeStep } from "./components/DeskPanel";
import { FolderFocusView } from "./components/FolderFocusView";
import { FolderPanel } from "./components/FolderPanel";
import { Header } from "./components/Header";
import type { NotificationControlState } from "./components/Header";
import { ArrowLeftIcon, ArrowRightIcon } from "./components/Icons";
import { PhoneSwipeBar, PhoneTabs } from "./components/PhoneNav";
import { PositionStrip } from "./components/PositionStrip";
import type { StripPanelMeta } from "./components/PositionStrip";
import { SlimTab } from "./components/SlimTab";
import {
  applyAgentUpdate,
  applyDirectMessageCreated,
  applyFullCommandOutput,
  applyPostCreated,
  applySnapshot,
  applySSEDelta,
  applyTranscriptLoaded,
  INITIAL_STORE_STATE,
} from "./state/sessionStore";
import type { SessionStoreState } from "./state/sessionStore";
import { formatTime } from "./utils/format";
import { attachScrollReveal } from "./utils/scrollReveal";
import { useIsPhone } from "./utils/useIsPhone";

const BOARD_WIDTH = 640;
const DESK_WIDTH = 680;
const FOLDER_WIDTH = 1000;
const MUTE_STORAGE_KEY = "bh_notifications_muted";

type FocusTarget = { kind: "agent"; name: string } | { kind: "folder" } | null;

type BootPhase =
  | { status: "loading" }
  | { status: "ready" }
  | { status: "auth_required"; message: string }
  | { status: "error"; message: string };

function readInitialMute(): boolean {
  try {
    return window.localStorage.getItem(MUTE_STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

function readNotificationSupport(): Pick<
  NotificationControlState,
  "supported" | "permission"
> {
  if (typeof window === "undefined" || typeof Notification === "undefined") {
    return { supported: false, permission: "unsupported" };
  }
  return { supported: true, permission: Notification.permission };
}

function isEditableElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (target.isContentEditable) return true;
  return false;
}

function buildAgentStripSubtitle(agent: AgentView): string {
  if (agent.state === "working") {
    return (
      agent.current_activity_desc ||
      (agent.current_activity_cmd
        ? `Running ${agent.current_activity_cmd}`
        : `Working · turn ${Math.max(1, agent.turn_number)}`)
    );
  }
  if (agent.state === "paused") {
    return "Paused";
  }
  if (agent.state === "failed") {
    return agent.last_failure_reason
      ? `Failed: ${agent.last_failure_reason}`
      : "Failed";
  }
  const lastStep = [...agent.recent_steps]
    .filter((s) => s.ended_at !== null || s.step_kind !== "command")
    .sort((a, b) => b.id - a.id)[0];
  if (lastStep) {
    return `Idle. Last did: ${summarizeStep(lastStep)}`;
  }
  return "Idle";
}

export function App() {
  const [boot, setBoot] = useState<BootPhase>({ status: "loading" });
  const [store, setStore] = useState<SessionStoreState>(INITIAL_STORE_STATE);
  const [focusedPanel, setFocusedPanel] = useState<FocusTarget>(null);
  const [selectedSharedPath, setSelectedSharedPath] = useState<string | null>(
    null,
  );
  const [jumpToPostId, setJumpToPostId] = useState<number | null>(null);
  const [transcriptLoadingAgent, setTranscriptLoadingAgent] = useState<
    string | null
  >(null);
  const [headerBusy, setHeaderBusy] = useState<"pause" | "stop" | null>(null);
  const [sseStatus, setSseStatus] = useState<
    "connecting" | "open" | "reconnecting"
  >("connecting");
  const [nowMs, setNowMs] = useState(() => Date.now());

  // Notification bell state
  const [notifState, setNotifState] = useState<NotificationControlState>(() => ({
    ...readNotificationSupport(),
    muted: readInitialMute(),
  }));
  const notifStateRef = useRef(notifState);
  notifStateRef.current = notifState;

  // Row scroll & viewport measurement
  const rowRef = useRef<HTMLDivElement | null>(null);
  const [rowScrollLeft, setRowScrollLeft] = useState(0);
  const [rowClientWidth, setRowClientWidth] = useState(1440);
  const pendingRowScrollRef = useRef<number | null>(null);

  // Phone: swipeable cards, one per panel; the card in view owns the docked message box
  const isPhone = useIsPhone();
  const isPhoneRef = useRef(isPhone);
  isPhoneRef.current = isPhone;
  const [phoneIndex, setPhoneIndex] = useState(0);
  const [dockEl, setDockEl] = useState<HTMLDivElement | null>(null);
  const pendingPhoneIndexRef = useRef<number | null>(null);
  const snapshotRefreshTimerRef = useRef<number | null>(null);
  const hiddenAtRef = useRef<number | null>(null);
  const initialLastEventIdRef = useRef<number | null>(null);

  const snapshot = store.snapshot;

  // Keep document title synchronized with session title
  useEffect(() => {
    if (snapshot?.session.title) {
      document.title = `${snapshot.session.title} · board-harness`;
    }
  }, [snapshot?.session.title]);

  // Live clock tick (1s while any agent is working, 15s otherwise)
  const anyWorking = useMemo(
    () => snapshot?.agents.some((a) => a.state === "working") ?? false,
    [snapshot?.agents],
  );

  useEffect(() => {
    if (store.stopping) return;
    const interval = anyWorking ? 1000 : 15000;
    const id = window.setInterval(() => setNowMs(Date.now()), interval);
    return () => window.clearInterval(id);
  }, [anyWorking, store.stopping]);

  const transitionToAuthRequired = useCallback(
    (status: number, detail?: string) => {
      if (snapshotRefreshTimerRef.current !== null) {
        window.clearTimeout(snapshotRefreshTimerRef.current);
        snapshotRefreshTimerRef.current = null;
      }
      setBoot({
        status: "auth_required",
        message:
          status === 403
            ? detail ||
              "Access denied. Open this page via http://localhost:<port>."
            : "The session server restarted or this browser link expired. Run the command below to reopen the page.",
      });
    },
    [],
  );

  const loadSnapshotNow = useCallback(async () => {
    const snap = await fetchSnapshot();
    setStore((prev) => applySnapshot(prev, snap));
    setSelectedSharedPath((cur) => {
      if (cur && snap.shared_files.some((f) => f.path === cur)) return cur;
      return snap.shared_files[0]?.path ?? null;
    });
    return snap;
  }, []);

  const scheduleSnapshotRefresh = useCallback(() => {
    if (snapshotRefreshTimerRef.current !== null) return;
    snapshotRefreshTimerRef.current = window.setTimeout(() => {
      snapshotRefreshTimerRef.current = null;
      void loadSnapshotNow().catch((err) => {
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
          transitionToAuthRequired(err.status, err.detail);
        }
        // Ignore transient network resync errors; SSE reconnect will retry
      });
    }, 250);
  }, [loadSnapshotNow, transitionToAuthRequired]);

  // Boot: check window.location.hash for #<nonce> -> POST /api/auth/exchange + clear hash -> GET /api/snapshot
  const runBoot = useCallback(async () => {
    setBoot({ status: "loading" });
    try {
      const rawHash = window.location.hash;
      if (rawHash && rawHash.length > 1) {
        const nonce = decodeURIComponent(rawHash.slice(1)).trim();
        // Always scrub single-use nonce from address bar
        window.history.replaceState(
          null,
          "",
          window.location.pathname + window.location.search,
        );
        if (nonce) {
          try {
            await exchangeAuthNonce(nonce);
          } catch (err) {
            // If nonce was already consumed on an earlier visit, the HttpOnly cookie
            // may still be valid; proceed to fetchSnapshot before concluding 401.
            if (!(err instanceof ApiError && err.status === 401)) {
              throw err;
            }
          }
        }
      }

      const snap = await loadSnapshotNow();
      initialLastEventIdRef.current = snap.last_event_id;
      setStore((prev) => (prev.stopping ? { ...prev, stopping: false } : prev));
      setSseStatus("connecting");
      setBoot({ status: "ready" });
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
        setBoot({
          status: "auth_required",
          message:
            err.status === 403
              ? "Access denied. Open this page via http://localhost:<port>."
              : "This browser tab needs a fresh single-use link to connect to the session.",
        });
      } else {
        setBoot({
          status: "error",
          message:
            err instanceof Error
              ? err.message
              : "Could not connect to the board-harness server.",
        });
      }
    }
  }, [loadSnapshotNow]);

  useEffect(() => {
    void runBoot();
    return () => {
      if (snapshotRefreshTimerRef.current !== null) {
        window.clearTimeout(snapshotRefreshTimerRef.current);
      }
    };
  }, [runBoot]);

  // Compute panel geometry & metadata
  const { panels, totalWidth } = useMemo(() => {
    if (!snapshot) return { panels: [] as StripPanelMeta[], totalWidth: 0 };
    const list: StripPanelMeta[] = [];
    let offset = 0;

    const latestPost =
      snapshot.posts.length > 0
        ? snapshot.posts[snapshot.posts.length - 1]
        : null;
    const boardSub =
      snapshot.posts.length === 0
        ? "No posts yet"
        : `${snapshot.posts.length} ${snapshot.posts.length === 1 ? "post" : "posts"}${latestPost ? ` · last at ${formatTime(latestPost.created_at)}` : ""}`;

    list.push({
      id: "board",
      kind: "board",
      name: "Board",
      width: BOARD_WIDTH,
      offset,
      subtitle: boardSub,
    });
    offset += BOARD_WIDTH;

    for (const agent of snapshot.agents) {
      list.push({
        id: `agent:${agent.name}`,
        kind: "agent",
        name: agent.name,
        width: DESK_WIDTH,
        offset,
        subtitle: buildAgentStripSubtitle(agent),
        agentState: agent.state,
      });
      offset += DESK_WIDTH;
    }

    const latestFile = [...snapshot.shared_files].sort((a, b) =>
      b.last_updated_at.localeCompare(a.last_updated_at),
    )[0];
    const folderSub =
      snapshot.shared_files.length === 0
        ? "No files yet"
        : `${snapshot.shared_files.length} ${snapshot.shared_files.length === 1 ? "item" : "items"}${latestFile ? ` · ${latestFile.path} saved ${formatTime(latestFile.last_updated_at)}` : ""}`;

    list.push({
      id: "folder",
      kind: "folder",
      name: "Shared folder",
      width: FOLDER_WIDTH,
      offset,
      subtitle: folderSub,
    });
    offset += FOLDER_WIDTH;

    return { panels: list, totalWidth: offset };
  }, [snapshot]);

  const scrollRowToOffset = useCallback((left: number, smooth = true) => {
    const el = rowRef.current;
    if (!el) {
      pendingRowScrollRef.current = left;
      return;
    }
    const maxScroll = Math.max(0, el.scrollWidth - el.clientWidth);
    const clamped = Math.max(0, Math.min(maxScroll, left));
    el.scrollTo({ left: clamped, behavior: smooth ? "smooth" : "auto" });
  }, []);

  // Load full transcript whenever an agent desk is opened in focus mode
  const loadTranscriptForAgent = useCallback(async (agentName: string) => {
    setTranscriptLoadingAgent(agentName);
    try {
      const steps = await fetchAgentTranscript(agentName);
      setStore((prev) => applyTranscriptLoaded(prev, agentName, steps));
    } catch {
      // Keep snapshot.recent_steps visible if transcript fetch fails
    } finally {
      setTranscriptLoadingAgent((cur) => (cur === agentName ? null : cur));
    }
  }, []);

  const openAgentFocus = useCallback(
    (name: string) => {
      setFocusedPanel({ kind: "agent", name });
      void loadTranscriptForAgent(name);
    },
    [loadTranscriptForAgent],
  );

  const openFolderFocus = useCallback((path?: string) => {
    if (path) setSelectedSharedPath(path);
    setFocusedPanel({ kind: "folder" });
  }, []);

  const exitFocusToPanel = useCallback(
    (panelId?: string) => {
      const targetId =
        panelId ??
        (focusedPanel?.kind === "agent"
          ? `agent:${focusedPanel.name}`
          : focusedPanel?.kind === "folder"
            ? "folder"
            : "board");
      const meta = panels.find((p) => p.id === targetId);
      pendingRowScrollRef.current = meta ? meta.offset : 0;
      pendingPhoneIndexRef.current = Math.max(0, panels.findIndex((p) => p.id === targetId));
      setFocusedPanel(null);
    },
    [focusedPanel, panels],
  );

  // Fire browser Web Notification ONLY for server-emitted SSE `notification` events
  const dispatchBrowserNotification = useCallback(
    (event: NotificationEvent) => {
      const current = notifStateRef.current;
      if (
        !current.supported ||
        current.permission !== "granted" ||
        current.muted
      ) {
        return;
      }
      try {
        const note = new Notification(event.title, {
          body: event.body,
          tag: `${event.kind}:${event.post_id ?? event.agent_name ?? event.milestone_usd ?? "session"}`,
        });
        note.onclick = () => {
          window.focus();
          if (event.kind === "mention_user" && event.post_id !== null) {
            setFocusedPanel(null);
            pendingRowScrollRef.current = 0;
            setJumpToPostId(event.post_id);
          } else if (event.kind === "dm_reply" && event.agent_name) {
            openAgentFocus(event.agent_name);
          }
          note.close();
        };
      } catch {
        // Ignore browser notification errors in restricted contexts
      }
    },
    [openAgentFocus],
  );

  // Trigger debounced snapshot resync cleanly when applySSEDelta bumps snapshotRefreshSeq
  useEffect(() => {
    if (store.snapshotRefreshSeq > 0) {
      scheduleSnapshotRefresh();
    }
  }, [store.snapshotRefreshSeq, scheduleSnapshotRefresh]);

  // Subscribe to EventSource('/api/events') once booted
  useEffect(() => {
    if (boot.status !== "ready") return;

    const unsubscribeAuth = onAuthError((err) => {
      transitionToAuthRequired(err.status, err.detail);
    });

    const handleSnapshotSync = () => {
      void loadSnapshotNow().catch((err) => {
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
          transitionToAuthRequired(err.status, err.detail);
        }
      });
    };

    const unsubscribe = subscribeSessionEvents({
      initialLastEventId: initialLastEventIdRef.current,
      onDelta: (eventType, payload, eventId) => {
        setStore((prev) => {
          const res = applySSEDelta(prev, eventType, payload, eventId);
          if (!res.needsSnapshotRefresh) return res.state;
          return {
            ...res.state,
            snapshotRefreshSeq: res.state.snapshotRefreshSeq + 1,
          };
        });
      },
      onNotification: (event) => {
        dispatchBrowserNotification(event);
      },
      onResyncRequired: handleSnapshotSync,
      onAuthError: transitionToAuthRequired,
      onConnectionChange: setSseStatus,
    });

    const handleVisibility = () => {
      if (document.visibilityState === "hidden") {
        hiddenAtRef.current = Date.now();
      } else if (document.visibilityState === "visible") {
        const awayMs =
          hiddenAtRef.current !== null ? Date.now() - hiddenAtRef.current : 0;
        hiddenAtRef.current = null;
        if (awayMs >= 5000) {
          handleSnapshotSync();
        }
      }
    };

    document.addEventListener("visibilitychange", handleVisibility);
    return () => {
      unsubscribe();
      unsubscribeAuth();
      document.removeEventListener("visibilitychange", handleVisibility);
    };
  }, [
    boot.status,
    dispatchBrowserNotification,
    loadSnapshotNow,
    transitionToAuthRequired,
  ]);

  // Measure horizontal row scroll + resize, and restore pending scroll after exiting focus
  useEffect(() => {
    if (focusedPanel !== null) return;
    const el = rowRef.current;
    if (!el) return;

    const cleanupScrollReveal = attachScrollReveal(el);

    const syncMetrics = () => {
      setRowScrollLeft(el.scrollLeft);
      setRowClientWidth(el.clientWidth || 1440);
      if (isPhoneRef.current) {
        const center = el.scrollLeft + el.clientWidth / 2;
        let best = 0;
        let bestDist = Infinity;
        Array.from(el.children).forEach((child, i) => {
          const kid = child as HTMLElement;
          const dist = Math.abs(kid.offsetLeft + kid.offsetWidth / 2 - center);
          if (dist < bestDist) {
            bestDist = dist;
            best = i;
          }
        });
        setPhoneIndex(best);
      }
    };

    if (isPhoneRef.current && pendingPhoneIndexRef.current !== null) {
      const kid = el.children[pendingPhoneIndexRef.current] as HTMLElement | undefined;
      pendingPhoneIndexRef.current = null;
      pendingRowScrollRef.current = null;
      if (kid) el.scrollLeft = kid.offsetLeft - (el.clientWidth - kid.offsetWidth) / 2;
    }

    if (pendingRowScrollRef.current !== null) {
      const target = pendingRowScrollRef.current;
      pendingRowScrollRef.current = null;
      const maxScroll = Math.max(0, el.scrollWidth - el.clientWidth);
      el.scrollLeft = Math.max(0, Math.min(maxScroll, target));
    }
    syncMetrics();

    el.addEventListener("scroll", syncMetrics, { passive: true });
    const ro = new ResizeObserver(syncMetrics);
    ro.observe(el);

    return () => {
      cleanupScrollReveal();
      el.removeEventListener("scroll", syncMetrics);
      ro.disconnect();
    };
  }, [focusedPanel, panels.length, isPhone]);

  // Focus index & position strip math
  const focusedPanelId =
    focusedPanel?.kind === "agent"
      ? `agent:${focusedPanel.name}`
      : focusedPanel?.kind === "folder"
        ? "folder"
        : null;

  const focusedIndex =
    focusedPanelId !== null
      ? panels.findIndex((p) => p.id === focusedPanelId)
      : -1;

  const {
    viewportLeftPct,
    viewportWidthPct,
    activePanelId,
    canMoveLeft,
    canMoveRight,
    cutOffLeftPanels,
    cutOffRightPanels,
  } = useMemo(() => {
    if (panels.length === 0 || totalWidth === 0) {
      return {
        viewportLeftPct: 0,
        viewportWidthPct: 100,
        activePanelId: "board",
        canMoveLeft: false,
        canMoveRight: false,
        cutOffLeftPanels: [] as StripPanelMeta[],
        cutOffRightPanels: [] as StripPanelMeta[],
      };
    }

    if (focusedIndex >= 0) {
      const focused = panels[focusedIndex];
      return {
        viewportLeftPct: (focused.offset / totalWidth) * 100,
        viewportWidthPct: (focused.width / totalWidth) * 100,
        activePanelId: focused.id,
        canMoveLeft: focusedIndex > 0,
        canMoveRight: focusedIndex < panels.length - 1,
        cutOffLeftPanels: [] as StripPanelMeta[],
        cutOffRightPanels: [] as StripPanelMeta[],
      };
    }

    const leftPct = (rowScrollLeft / totalWidth) * 100;
    const widthPct = Math.min(1, rowClientWidth / totalWidth) * 100;
    const viewRight = rowScrollLeft + rowClientWidth;

    // Active panel is the leftmost panel mostly visible
    const active =
      panels.find((p) => p.offset + p.width * 0.5 > rowScrollLeft) ?? panels[0];

    // Panels cut off or off-screen to the left (hide once a meaningful slice is already interactive)
    const cutOffLeft = panels.filter((p) => {
      if (p.offset >= rowScrollLeft - 8) return false;
      const visiblePx = Math.max(
        0,
        Math.min(p.offset + p.width, viewRight) - Math.max(p.offset, rowScrollLeft),
      );
      return visiblePx < Math.min(p.width * 0.5, 220);
    });

    // Panels cut off or off-screen to the right (hide once a meaningful slice is already interactive)
    const cutOff = panels.filter((p) => {
      if (p.offset + p.width <= viewRight + 8) return false;
      const visiblePx = Math.max(
        0,
        Math.min(p.offset + p.width, viewRight) - Math.max(p.offset, rowScrollLeft),
      );
      return visiblePx < Math.min(p.width * 0.5, 220);
    });

    return {
      viewportLeftPct: leftPct,
      viewportWidthPct: widthPct,
      activePanelId: active.id,
      canMoveLeft: rowScrollLeft > 4,
      canMoveRight: viewRight < totalWidth - 4,
      cutOffLeftPanels: cutOffLeft,
      cutOffRightPanels: cutOff,
    };
  }, [panels, totalWidth, focusedIndex, rowScrollLeft, rowClientWidth]);

  const navigatePanelId = useCallback(
    (panelId: string) => {
      if (focusedPanel !== null) {
        if (panelId === "board") {
          exitFocusToPanel("board");
        } else if (panelId === "folder") {
          openFolderFocus();
        } else if (panelId.startsWith("agent:")) {
          openAgentFocus(panelId.slice("agent:".length));
        }
        return;
      }
      const meta = panels.find((p) => p.id === panelId);
      if (meta) {
        scrollRowToOffset(meta.offset, true);
      }
    },
    [focusedPanel, panels, exitFocusToPanel, openFolderFocus, openAgentFocus, scrollRowToOffset],
  );

  // Phone: tabs and the swipe bar move between cards (leaving an opened desk or folder first)
  const goToPhonePanel = useCallback(
    (index: number) => {
      if (focusedPanel !== null) {
        pendingPhoneIndexRef.current = index;
        setFocusedPanel(null);
        return;
      }
      const el = rowRef.current;
      const kid = el?.children[index] as HTMLElement | undefined;
      if (!el || !kid) return;
      el.scrollTo({
        left: kid.offsetLeft - (el.clientWidth - kid.offsetWidth) / 2,
        behavior: "smooth",
      });
    },
    [focusedPanel],
  );

  const handleMoveLeft = useCallback(() => {
    if (panels.length === 0) return;
    if (focusedIndex > 0) {
      navigatePanelId(panels[focusedIndex - 1].id);
      return;
    }
    // In row mode: find the rightmost panel whose offset is strictly left of current scrollLeft
    const prev = [...panels]
      .reverse()
      .find((p) => p.offset < rowScrollLeft - 12);
    scrollRowToOffset(prev ? prev.offset : 0, true);
  }, [panels, focusedIndex, rowScrollLeft, navigatePanelId, scrollRowToOffset]);

  const handleMoveRight = useCallback(() => {
    if (panels.length === 0) return;
    if (focusedIndex >= 0 && focusedIndex < panels.length - 1) {
      navigatePanelId(panels[focusedIndex + 1].id);
      return;
    }
    // In row mode: bring the first cut-off right panel into view, or advance to the next panel start
    const target =
      cutOffRightPanels[0] ??
      panels.find((p) => p.offset > rowScrollLeft + 12);
    if (target) {
      scrollRowToOffset(target.offset, true);
    }
  }, [
    panels,
    focusedIndex,
    cutOffRightPanels,
    rowScrollLeft,
    navigatePanelId,
    scrollRowToOffset,
  ]);

  // Global keyboard navigation: ← / → (when not typing) and Escape to leave focus mode
  useEffect(() => {
    if (boot.status !== "ready") return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (isEditableElement(e.target)) return;
      if (e.key === "ArrowLeft") {
        if (canMoveLeft) {
          e.preventDefault();
          handleMoveLeft();
        }
      } else if (e.key === "ArrowRight") {
        if (canMoveRight) {
          e.preventDefault();
          handleMoveRight();
        }
      } else if (e.key === "Escape" && focusedPanel !== null) {
        e.preventDefault();
        exitFocusToPanel();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [
    boot.status,
    canMoveLeft,
    canMoveRight,
    focusedPanel,
    handleMoveLeft,
    handleMoveRight,
    exitFocusToPanel,
  ]);

  // Header actions
  const handleToggleNotifications = async () => {
    if (!notifState.supported) return;
    if (notifState.permission === "default") {
      try {
        const perm = await Notification.requestPermission();
        const muted = false;
        try {
          window.localStorage.setItem(MUTE_STORAGE_KEY, "0");
        } catch {
          // ignore storage errors
        }
        setNotifState({ supported: true, permission: perm, muted });
      } catch {
        // ignore permission prompt cancellation
      }
      return;
    }
    if (notifState.permission === "granted") {
      const nextMuted = !notifState.muted;
      try {
        window.localStorage.setItem(MUTE_STORAGE_KEY, nextMuted ? "1" : "0");
      } catch {
        // ignore
      }
      setNotifState((prev) => ({ ...prev, muted: nextMuted }));
    }
  };

  const handlePauseOrUnpauseSession = async () => {
    if (!snapshot || headerBusy !== null) return;
    setHeaderBusy("pause");
    try {
      const nextSnap =
        snapshot.session.status === "paused"
          ? await unpauseSession()
          : await pauseSession();
      setStore((prev) => applySnapshot(prev, nextSnap));
    } finally {
      setHeaderBusy(null);
    }
  };

  const handleStopSession = async () => {
    if (headerBusy !== null || store.stopping) return;
    setHeaderBusy("stop");
    try {
      const res = await stopSession();
      if (res.stopping) {
        setStore((prev) => ({ ...prev, stopping: true }));
      }
    } finally {
      setHeaderBusy(null);
    }
  };

  // Board & Agent actions
  const handleCreatePost = async (body: string) => {
    const post = await createPost(body);
    setStore((prev) => applyPostCreated(prev, post));
  };

  const handleSendDM = async (name: string, body: string) => {
    const dm = await sendDirectMessage(name, body);
    setStore((prev) => applyDirectMessageCreated(prev, dm));
  };

  const handleInterruptAgent = async (name: string) => {
    const updated = await interruptAgent(name);
    setStore((prev) => applyAgentUpdate(prev, updated));
  };

  const handlePauseAgent = async (name: string) => {
    const updated = await pauseAgent(name);
    setStore((prev) => applyAgentUpdate(prev, updated));
  };

  const handleUnpauseAgent = async (name: string) => {
    const updated = await unpauseAgent(name);
    setStore((prev) => applyAgentUpdate(prev, updated));
  };

  const handleRestartAgent = async (name: string) => {
    const updated = await restartAgent(name);
    setStore((prev) => applyAgentUpdate(prev, updated));
  };

  const handleLoadFullOutput = async (name: string, cmdId: string) => {
    const res = await fetchCommandOutput(name, cmdId);
    setStore((prev) => applyFullCommandOutput(prev, name, cmdId, res.output));
  };

  const handleJumpToPost = useCallback((postId: number) => {
    setFocusedPanel(null);
    pendingRowScrollRef.current = 0;
    setJumpToPostId(postId);
  }, []);

  // Boot / auth / error screens
  if (boot.status === "loading") {
    return (
      <div className="boot-shell">
        <div className="boot-card">
          <span className="desks-header-meta-sub">board-harness</span>
          <h1 className="serif">Opening session…</h1>
          <p>Loading the board, agent desks, and shared folder.</p>
        </div>
      </div>
    );
  }

  if (boot.status === "auth_required") {
    return (
      <div className="boot-shell">
        <div className="boot-card">
          <span className="desks-header-meta-sub">board-harness</span>
          <h1 className="serif">Open from the launcher</h1>
          <p>{boot.message}</p>
          <pre className="mono boot-cmd">board-harness open</pre>
          <div>
            <button
              type="button"
              className="btn-primary"
              onClick={() => void runBoot()}
            >
              Retry connection
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (boot.status === "error" || !snapshot) {
    return (
      <div className="boot-shell">
        <div className="boot-card">
          <span className="desks-header-meta-sub">board-harness</span>
          <h1 className="serif">Could not reach the session server</h1>
          <p>{boot.status === "error" ? boot.message : "No session data."}</p>
          <div>
            <button
              type="button"
              className="btn-primary"
              onClick={() => void runBoot()}
            >
              Try again
            </button>
          </div>
        </div>
      </div>
    );
  }

  const agentNames = snapshot.agents.map((a) => a.name);
  const focusedAgent =
    focusedPanel?.kind === "agent"
      ? snapshot.agents.find((a) => a.name === focusedPanel.name) ?? null
      : null;

  const cutOffLeftNames = cutOffLeftPanels.map((p) =>
    p.kind === "board" ? "board" : p.kind === "folder" ? "folder" : p.name,
  );
  const cutOffLeftLabel =
    cutOffLeftNames.length <= 3
      ? cutOffLeftNames.join(", ")
      : `+${cutOffLeftNames.length - 2}, ${cutOffLeftNames.slice(-2).join(", ")}`;

  const cutOffNames = cutOffRightPanels.map((p) =>
    p.kind === "folder" ? "folder" : p.name,
  );
  const cutOffLabel =
    cutOffNames.length <= 3
      ? cutOffNames.join(", ")
      : `${cutOffNames.slice(0, 2).join(", ")} +${cutOffNames.length - 2}`;

  return (
    <div className={`desks-page${isPhone ? " is-phone" : ""}`}>
      {/* Shared SVG filter removing amber working glow from non-working <img> portraits */}
      <svg
        width="0"
        height="0"
        aria-hidden="true"
        style={{ position: "absolute", width: 0, height: 0, overflow: "hidden" }}
      >
        <defs>
          <filter
            id="bh-idle-portrait"
            colorInterpolationFilters="sRGB"
          >
            <feColorMatrix
              type="matrix"
              values="1 0 0 0 0  0 1 0 0 0  0 0 1 0 0  -2.6 0 2.6 1.15 0"
            />
          </filter>
        </defs>
      </svg>

      <Header
        session={snapshot.session}
        nowMs={nowMs}
        stopping={store.stopping}
        busyAction={headerBusy}
        notificationState={notifState}
        onToggleNotifications={() => void handleToggleNotifications()}
        onPauseOrUnpause={() => void handlePauseOrUnpauseSession()}
        onStopSession={() => void handleStopSession()}
      />

      {store.stopping && (
        <div className="stopping-banner" role="status">
          {sseStatus === "reconnecting" ? (
            <>
              Session stopped. Run{" "}
              <code className="mono">board-harness resume</code> and{" "}
              <code className="mono">board-harness open</code> when you want to
              continue.
            </>
          ) : (
            "Session is stopping. Agents are exiting cleanly and containers will shut down shortly."
          )}
        </div>
      )}

      {!store.stopping && sseStatus === "reconnecting" && (
        <div className="stopping-banner" role="status">
          Connection to the session server was interrupted. Reconnecting… If you
          stopped and resumed the session, run{" "}
          <code className="mono">board-harness open</code>.
        </div>
      )}

      {isPhone && (
        <PhoneTabs
          panels={panels}
          activeIndex={focusedPanel !== null ? focusedIndex : phoneIndex}
          onSelect={goToPhonePanel}
        />
      )}

      <main className={`desks-main${focusedPanel !== null ? " is-focus" : ""}`}>
        {focusedPanel === null ? (
          <>
            <div ref={rowRef} className="desks-row">
              <BoardPanel
                posts={snapshot.posts}
                agents={snapshot.agents}
                sharedFiles={snapshot.shared_files}
                stopping={store.stopping}
                jumpToPostId={jumpToPostId}
                onJumpHandled={() => setJumpToPostId(null)}
                onCreatePost={handleCreatePost}
                onOpenSharedFile={(path) => openFolderFocus(path)}
                dockTarget={isPhone && phoneIndex === 0 ? dockEl : null}
              />

              {snapshot.agents.map((agent, agentIdx) => (
                <DeskPanel
                  key={agent.name}
                  agent={agent}
                  agentNames={agentNames}
                  liveOutput={store.liveOutputByAgent[agent.name] ?? ""}
                  nowMs={nowMs}
                  stopping={store.stopping}
                  sessionPaused={snapshot.session.status === "paused"}
                  onInterrupt={handleInterruptAgent}
                  onPause={handlePauseAgent}
                  onUnpause={handleUnpauseAgent}
                  onRestart={handleRestartAgent}
                  onSendDM={handleSendDM}
                  onLoadFullOutput={handleLoadFullOutput}
                  onOpenDesk={openAgentFocus}
                  onJumpToPost={handleJumpToPost}
                  onOpenSharedFile={(path) => openFolderFocus(path)}
                  dockTarget={isPhone && phoneIndex === agentIdx + 1 ? dockEl : null}
                />
              ))}

              <FolderPanel
                files={snapshot.shared_files}
                selectedPath={selectedSharedPath}
                networkMode={snapshot.session.network_mode}
                sharedRevision={store.sharedRevision}
                onSelectPath={setSelectedSharedPath}
                onOpenFolderFocus={openFolderFocus}
              />
            </div>

            {!isPhone && cutOffLeftPanels.length > 0 && (
              <button
                type="button"
                className="prev-pill"
                aria-label={`Move left to ${cutOffLeftPanels[cutOffLeftPanels.length - 1].name}`}
                onClick={() =>
                  scrollRowToOffset(
                    cutOffLeftPanels[cutOffLeftPanels.length - 1].offset,
                    true,
                  )
                }
              >
                <ArrowLeftIcon size={17} />
                {cutOffLeftLabel}
              </button>
            )}

            {!isPhone && cutOffRightPanels.length > 0 && (
              <button
                type="button"
                className="next-pill"
                aria-label={`Move right to ${cutOffRightPanels[0].name}`}
                onClick={handleMoveRight}
              >
                {cutOffLabel}
                <ArrowRightIcon size={17} />
              </button>
            )}
          </>
        ) : (
          <>
            {/* Slim vertical tabs for panels before the focused panel */}
            {panels.slice(0, Math.max(0, focusedIndex)).map((panel) => (
              <SlimTab
                key={panel.id}
                kind={panel.kind}
                name={panel.name}
                side="left"
                subtitle={
                  panel.kind === "board"
                    ? `${snapshot.posts.length} ${snapshot.posts.length === 1 ? "post" : "posts"}`
                    : undefined
                }
                agentState={panel.agentState}
                onClick={() => navigatePanelId(panel.id)}
              />
            ))}

            {/* Focused Desk or Shared Folder (container-query host ensures active pane stays responsive & uncrushed) */}
            <div className="focus-pane-host">
              {focusedAgent ? (
                <DeskFocusView
                  key={focusedAgent.name}
                  agent={focusedAgent}
                  agentNames={agentNames}
                  transcript={store.transcriptsByAgent[focusedAgent.name]}
                  transcriptLoading={
                    transcriptLoadingAgent === focusedAgent.name
                  }
                  liveOutput={store.liveOutputByAgent[focusedAgent.name] ?? ""}
                  nowMs={nowMs}
                  stopping={store.stopping}
                  sessionPaused={snapshot.session.status === "paused"}
                  onBackToRow={() => exitFocusToPanel(`agent:${focusedAgent.name}`)}
                  onInterrupt={handleInterruptAgent}
                  onPause={handlePauseAgent}
                  onUnpause={handleUnpauseAgent}
                  onRestart={handleRestartAgent}
                  onSendDM={handleSendDM}
                  onLoadFullOutput={handleLoadFullOutput}
                  onJumpToPost={handleJumpToPost}
                  onOpenSharedFile={(path) => openFolderFocus(path)}
                />
              ) : (
                <FolderFocusView
                  files={snapshot.shared_files}
                  selectedPath={selectedSharedPath}
                  hostSharedPath={snapshot.session.host_shared_path}
                  networkMode={snapshot.session.network_mode}
                  sharedRevision={store.sharedRevision}
                  onSelectPath={setSelectedSharedPath}
                  onBackToRow={() => exitFocusToPanel("folder")}
                />
              )}
            </div>

            {/* Slim vertical tabs for panels after the focused panel */}
            {panels.slice(focusedIndex + 1).map((panel) => (
              <SlimTab
                key={panel.id}
                kind={panel.kind}
                name={panel.name}
                side="right"
                subtitle={
                  panel.kind === "board"
                    ? `${snapshot.posts.length} ${snapshot.posts.length === 1 ? "post" : "posts"}`
                    : undefined
                }
                agentState={panel.agentState}
                onClick={() => navigatePanelId(panel.id)}
              />
            ))}
          </>
        )}
      </main>

      {isPhone && focusedPanel === null && (
        <>
          <PhoneSwipeBar
            panels={panels}
            activeIndex={phoneIndex}
            onSelect={goToPhonePanel}
          />
          <div className="phone-dock" ref={setDockEl} />
        </>
      )}

      {!isPhone && (
      <PositionStrip
        panels={panels}
        totalWidth={totalWidth}
        viewportLeftPct={viewportLeftPct}
        viewportWidthPct={viewportWidthPct}
        isFocusMode={focusedPanel !== null}
        activePanelId={activePanelId}
        canMoveLeft={canMoveLeft}
        canMoveRight={canMoveRight}
        onMoveLeft={handleMoveLeft}
        onMoveRight={handleMoveRight}
        onSelectPanel={navigatePanelId}
      />
      )}
    </div>
  );
}
