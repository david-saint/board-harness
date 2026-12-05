import { useEffect, useMemo, useRef, useState } from "react";
import {
  fetchSharedDiff,
  fetchSharedFile,
  fetchSharedHistory,
} from "../api/client";
import type {
  NetworkMode,
  SharedDiffView,
  SharedFileContentView,
  SharedFileView,
  SharedVersionView,
} from "../api/types";
import {
  formatSharedAuthorMeta,
  formatSharedSavedClause,
  formatTime,
} from "../utils/format";
import { attachScrollReveal } from "../utils/scrollReveal";
import { formatFileListMeta } from "./FolderPanel";
import {
  BackToRowIcon,
  FileIcon,
  MacMonitorIcon,
  SymlinkIcon,
} from "./Icons";
import { SharedFilePreview } from "./SharedFilePreview";

interface FolderFocusViewProps {
  files: SharedFileView[];
  selectedPath: string | null;
  hostSharedPath: string;
  networkMode: NetworkMode;
  sharedRevision: number;
  onSelectPath: (path: string) => void;
  onBackToRow: () => void;
}

function describeVersionEvent(v: SharedVersionView): string {
  if (v.summary.trim()) return v.summary.trim();
  switch (v.event_type) {
    case "created":
      return v.is_symlink
        ? `Created symlink → ${v.symlink_target ?? ""}`
        : "Created file";
    case "modified":
      return "Saved changes";
    case "deleted":
      return "Deleted file";
    case "renamed":
      return v.old_path ? `Renamed from ${v.old_path}` : "Renamed file";
  }
}

async function copyToClipboard(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fallback below
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

interface FileViewSelection {
  path: string;
  mode: "read" | "diff";
  showingVersion: number;
  compareVersion: number | null;
}

function defaultSelectionForFile(file: SharedFileView): FileViewSelection {
  const canDiff = file.latest_version >= 2 && !file.is_symlink;
  return {
    path: file.path,
    mode: canDiff ? "diff" : "read",
    showingVersion: file.latest_version,
    compareVersion: canDiff ? file.latest_version - 1 : null,
  };
}

export function FolderFocusView({
  files,
  selectedPath,
  hostSharedPath,
  networkMode,
  sharedRevision,
  onSelectPath,
  onBackToRow,
}: FolderFocusViewProps) {
  const activeFile =
    files.find((f) => f.path === selectedPath) ?? files[0] ?? null;

  const [selection, setSelection] = useState<FileViewSelection | null>(() =>
    activeFile ? defaultSelectionForFile(activeFile) : null,
  );
  const [history, setHistory] = useState<SharedVersionView[]>([]);
  const [content, setContent] = useState<SharedFileContentView | null>(null);
  const [diff, setDiff] = useState<SharedDiffView | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copiedPath, setCopiedPath] = useState(false);

  const fileListRef = useRef<HTMLUListElement | null>(null);
  const historyListRef = useRef<HTMLOListElement | null>(null);

  useEffect(() => {
    const cleanA = attachScrollReveal(fileListRef.current);
    const cleanB = attachScrollReveal(historyListRef.current);
    return () => {
      cleanA();
      cleanB();
    };
  }, []);

  // Derive active selection synchronously so switching files never fires requests with a prior file's versions
  const effectiveSelection: FileViewSelection | null = useMemo(() => {
    if (!activeFile) return null;
    if (selection && selection.path === activeFile.path) {
      const clampedShow = Math.min(
        Math.max(1, selection.showingVersion),
        activeFile.latest_version,
      );
      const clampedCompare =
        selection.compareVersion !== null &&
        selection.compareVersion >= 1 &&
        selection.compareVersion <= activeFile.latest_version &&
        selection.compareVersion !== clampedShow
          ? selection.compareVersion
          : clampedShow >= 2
            ? clampedShow - 1
            : null;
      const validMode =
        selection.mode === "diff" &&
        !activeFile.is_symlink &&
        clampedCompare !== null
          ? "diff"
          : "read";
      return {
        path: activeFile.path,
        mode: validMode,
        showingVersion: clampedShow,
        compareVersion: clampedCompare,
      };
    }
    return defaultSelectionForFile(activeFile);
  }, [activeFile, selection]);

  const effectiveShow = effectiveSelection?.showingVersion ?? 1;
  const effectiveCompare = effectiveSelection?.compareVersion ?? null;
  const mode = effectiveSelection?.mode ?? "read";
  const canDiff =
    activeFile !== null &&
    !activeFile.is_symlink &&
    effectiveCompare !== null &&
    effectiveCompare !== effectiveShow;

  const updateSelection = (patch: Partial<Omit<FileViewSelection, "path">>) => {
    if (!activeFile || !effectiveSelection) return;
    setSelection({ ...effectiveSelection, ...patch, path: activeFile.path });
  };

  // Fetch version history
  useEffect(() => {
    if (!activeFile) {
      setHistory([]);
      return;
    }
    let cancelled = false;
    fetchSharedHistory(activeFile.path)
      .then((list) => {
        if (!cancelled) setHistory(list);
      })
      .catch(() => {
        if (!cancelled) setHistory([]);
      });
    return () => {
      cancelled = true;
    };
  }, [activeFile?.path, activeFile?.latest_version, sharedRevision]);

  // Fetch content or diff for selected version(s)
  useEffect(() => {
    if (!activeFile || !effectiveSelection) {
      setContent(null);
      setDiff(null);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);

    const run = async () => {
      try {
        if (
          effectiveSelection.mode === "diff" &&
          canDiff &&
          effectiveCompare !== null
        ) {
          const fromV = Math.min(effectiveCompare, effectiveShow);
          const toV = Math.max(effectiveCompare, effectiveShow);
          const d = await fetchSharedDiff(activeFile.path, fromV, toV);
          if (!cancelled) setDiff(d);
        } else {
          const c = await fetchSharedFile(activeFile.path, effectiveShow);
          if (!cancelled) setContent(c);
        }
      } catch (err) {
        if (!cancelled) {
          setError(
            err instanceof Error ? err.message : "Could not load file view.",
          );
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    };

    void run();
    return () => {
      cancelled = true;
    };
  }, [
    activeFile?.path,
    effectiveSelection?.mode,
    effectiveShow,
    effectiveCompare,
    canDiff,
    sharedRevision,
  ]);

  const historyNewestFirst = useMemo(
    () => [...history].sort((a, b) => b.version_num - a.version_num),
    [history],
  );

  const showingVersionRow = history.find(
    (v) => v.path === activeFile?.path && v.version_num === effectiveShow,
  );
  const matchedContent =
    content && content.path === activeFile?.path ? content : null;

  const savedClause = activeFile
    ? formatSharedSavedClause(
        effectiveShow,
        showingVersionRow
          ? showingVersionRow.author
          : matchedContent
            ? matchedContent.author
            : activeFile.last_author,
        showingVersionRow
          ? showingVersionRow.ambiguous
          : matchedContent
            ? matchedContent.ambiguous
            : activeFile.last_ambiguous,
        showingVersionRow?.created_at ??
          matchedContent?.created_at ??
          activeFile.last_updated_at,
      )
    : "";

  const handleCopyMacPath = async () => {
    if (!hostSharedPath) return;
    const ok = await copyToClipboard(hostSharedPath);
    if (ok) {
      setCopiedPath(true);
      window.setTimeout(() => setCopiedPath(false), 2200);
    }
  };

  return (
    <section
      id="folder-open"
      className="folder-focus"
      aria-label={
        activeFile
          ? `Shared folder, ${activeFile.path} open`
          : "Shared folder, opened"
      }
    >
      {/* Column 1: File sidebar (270px) */}
      <div className="folder-focus-sidebar">
        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          <h2
            className="serif"
            style={{
              fontSize: 26,
              fontWeight: 600,
              lineHeight: 1.1,
              letterSpacing: "-0.01em",
            }}
          >
            Shared folder
          </h2>
          <p
            style={{
              fontSize: 14,
              color: "var(--ink2)",
              display: "flex",
              alignItems: "center",
              gap: 8,
            }}
          >
            /shared · also on your Mac
            <MacMonitorIcon size={14} />
          </p>
        </div>

        <img
          src="/illustrations/folder.svg"
          alt="A clipped stack of proof sheets: the shared folder"
          className="folder-illustration is-focus"
          draggable={false}
        />

        {files.length === 0 ? (
          <p className="empty-quiet">No files in /shared yet.</p>
        ) : (
          <ul
            ref={fileListRef}
            aria-label="Files in /shared"
            className="folder-file-list"
            style={{ gap: 2 }}
          >
            {files.map((file) => {
              const isSelected = activeFile?.path === file.path;
              return (
                <li key={file.path}>
                  <button
                    type="button"
                    className="folder-file-btn"
                    aria-current={isSelected ? "true" : undefined}
                    onClick={() => onSelectPath(file.path)}
                  >
                    <span style={{ color: "var(--ink2)", paddingTop: 2 }}>
                      {file.is_symlink ? (
                        <SymlinkIcon size={15} />
                      ) : (
                        <FileIcon size={15} />
                      )}
                    </span>
                    <span
                      className={`mono folder-file-path${file.deleted ? " is-deleted" : ""}`}
                    >
                      {file.path}
                    </span>
                    <span />
                    <span className="folder-file-meta">
                      {formatFileListMeta(file)}
                    </span>
                  </button>
                </li>
              );
            })}
          </ul>
        )}
      </div>

      {/* Columns 2 & 3 wrapper: `display: contents` when wide (3-col), clean scroll column when narrow (2-col) */}
      <div className="folder-main-col">
      {/* Column 2: File content / diff viewer */}
      <div className="folder-viewer">
        <div className="folder-viewer-head is-focus">
          <div className="folder-viewer-title-block">
            <h3 className="mono folder-viewer-title">
              {activeFile ? activeFile.path : "No file selected"}
            </h3>
            {activeFile && <p className="folder-viewer-meta">{savedClause}</p>}
          </div>

          <div className="folder-viewer-tabs">
            {activeFile && (
              <>
                <button
                  type="button"
                  className="folder-mode-btn"
                  aria-pressed={mode === "read"}
                  onClick={() => updateSelection({ mode: "read" })}
                >
                  Read
                </button>
                {canDiff && effectiveCompare !== null && (
                  <button
                    type="button"
                    className="folder-mode-btn"
                    aria-pressed={mode === "diff"}
                    onClick={() => updateSelection({ mode: "diff" })}
                  >
                    Changes since v{Math.min(effectiveCompare, effectiveShow)}
                  </button>
                )}
              </>
            )}

            <button
              type="button"
              className="btn-link"
              style={{ height: 32, padding: "0 2px 0 8px" }}
              onClick={onBackToRow}
            >
              <BackToRowIcon size={14} />
              Back to the row
            </button>
          </div>
        </div>

        <SharedFilePreview
          file={activeFile}
          content={content}
          diff={diff}
          mode={mode}
          networkMode={networkMode}
          loading={loading}
          error={error}
          isFocus
        />
      </div>

      {/* Column 3: History & Mac path copy (290px) */}
      <aside
        className="folder-history-aside"
        aria-label={
          activeFile ? `History of ${activeFile.path}` : "File history"
        }
      >
        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
          <h3 className="desk-section-title">History</h3>
          <p style={{ fontSize: 13, color: "var(--ink3)" }}>
            Every save is kept. Pick one to read it, or to compare.
          </p>
        </div>

        {historyNewestFirst.length === 0 ? (
          <p className="empty-quiet">No saved versions yet.</p>
        ) : (
          <ol ref={historyListRef} className="history-list">
            {historyNewestFirst.map((ver) => {
              const isShowing = ver.version_num === effectiveShow;
              const isCompared =
                mode === "diff" &&
                canDiff &&
                ver.version_num === effectiveCompare;
              const authorMeta = formatSharedAuthorMeta(
                ver.author,
                ver.ambiguous,
              );
              const time = formatTime(ver.created_at);
              const leftMeta = [authorMeta, time].filter(Boolean).join(" · ");

              return (
                <li
                  key={ver.seq}
                  style={{ display: "flex", flexDirection: "column" }}
                >
                  <button
                    type="button"
                    className={`history-item-btn${isShowing ? " is-showing" : ""}`}
                    onClick={() => {
                      updateSelection({
                        showingVersion: ver.version_num,
                        compareVersion:
                          ver.version_num > 1 ? ver.version_num - 1 : null,
                        mode: ver.version_num > 1 ? mode : "read",
                      });
                    }}
                  >
                    <span className="mono history-item-ver">
                      v{ver.version_num}
                    </span>
                    <span className="history-item-summary">
                      {describeVersionEvent(ver)}
                    </span>
                    <span />
                    <span className="history-item-meta">
                      <span>{leftMeta || `v${ver.version_num}`}</span>
                      {isShowing && (
                        <span className="history-item-badge">Showing</span>
                      )}
                      {!isShowing && isCompared && (
                        <span className="history-item-badge">
                          Compared with
                        </span>
                      )}
                    </span>
                  </button>

                  {!isShowing &&
                    !isCompared &&
                    activeFile &&
                    !activeFile.is_symlink && (
                      <button
                        type="button"
                        className="history-compare-link"
                        onClick={() => {
                          updateSelection({
                            compareVersion: ver.version_num,
                            mode: "diff",
                          });
                        }}
                      >
                        Compare with v{effectiveShow}
                      </button>
                    )}
                </li>
              );
            })}
          </ol>
        )}

        {hostSharedPath && (
          <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
            <button
              type="button"
              className="copy-mac-btn"
              onClick={() => void handleCopyMacPath()}
              title={hostSharedPath}
            >
              <MacMonitorIcon size={15} />
              {copiedPath ? "Copied Mac path" : "Copy Mac path"}
            </button>
            <span className="mono copy-mac-path">{hostSharedPath}</span>
          </div>
        )}
      </aside>
      </div>
    </section>
  );
}
