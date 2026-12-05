import { useEffect, useRef, useState } from "react";
import { fetchSharedDiff, fetchSharedFile } from "../api/client";
import type {
  NetworkMode,
  SharedDiffView,
  SharedFileContentView,
  SharedFileView,
} from "../api/types";
import {
  formatSharedAuthorMeta,
  formatSharedSavedClause,
  formatTime,
} from "../utils/format";
import { attachScrollReveal } from "../utils/scrollReveal";
import {
  ChevronRightIcon,
  FileIcon,
  MacMonitorIcon,
  SymlinkIcon,
} from "./Icons";
import { SharedFilePreview } from "./SharedFilePreview";

interface FolderPanelProps {
  files: SharedFileView[];
  selectedPath: string | null;
  networkMode: NetworkMode;
  sharedRevision: number;
  onSelectPath: (path: string) => void;
  onOpenFolderFocus: (path?: string) => void;
}

export function formatFileListMeta(file: SharedFileView): string {
  const verLabel =
    file.version_count === 1 ? "1 version" : `${file.version_count} versions`;
  const author = formatSharedAuthorMeta(file.last_author, file.last_ambiguous);
  const time = formatTime(file.last_updated_at);
  const parts = [verLabel];
  if (author) parts.push(author);
  if (time) parts.push(time);
  if (file.is_symlink) parts.push("symlink");
  if (file.deleted) parts.push("deleted");
  return parts.join(" · ");
}

export function FolderPanel({
  files,
  selectedPath,
  networkMode,
  sharedRevision,
  onSelectPath,
  onOpenFolderFocus,
}: FolderPanelProps) {
  const [mode, setMode] = useState<"read" | "diff">("read");
  const [content, setContent] = useState<SharedFileContentView | null>(null);
  const [diff, setDiff] = useState<SharedDiffView | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const listRef = useRef<HTMLUListElement | null>(null);
  useEffect(() => attachScrollReveal(listRef.current), []);

  const activeFile =
    files.find((f) => f.path === selectedPath) ?? files[0] ?? null;

  const canDiff =
    activeFile !== null &&
    activeFile.latest_version >= 2 &&
    !activeFile.is_symlink;

  const effectiveMode = mode === "diff" && canDiff ? "diff" : "read";

  useEffect(() => {
    if (!activeFile) {
      setContent(null);
      setDiff(null);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);

    const load = async () => {
      try {
        if (effectiveMode === "diff" && canDiff) {
          const d = await fetchSharedDiff(
            activeFile.path,
            activeFile.latest_version - 1,
            activeFile.latest_version,
          );
          if (!cancelled) setDiff(d);
        } else {
          const c = await fetchSharedFile(activeFile.path);
          if (!cancelled) setContent(c);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Could not load file.");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    };

    void load();
    return () => {
      cancelled = true;
    };
  }, [
    activeFile?.path,
    activeFile?.latest_version,
    effectiveMode,
    canDiff,
    sharedRevision,
  ]);

  const matchedContent =
    content && content.path === activeFile?.path ? content : null;

  const savedClause = activeFile
    ? formatSharedSavedClause(
        matchedContent?.version_num ?? activeFile.latest_version,
        matchedContent ? matchedContent.author : activeFile.last_author,
        matchedContent ? matchedContent.ambiguous : activeFile.last_ambiguous,
        matchedContent?.created_at ?? activeFile.last_updated_at,
      )
    : "";

  return (
    <section
      id="folder"
      className="desks-panel folder-panel"
      aria-label="Shared folder"
    >
      {/* Left sidebar (300px) */}
      <div className="folder-sidebar">
        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          <h2 className="serif panel-h2">Shared folder</h2>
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
          className="folder-illustration"
          draggable={false}
        />

        <p style={{ fontSize: 14, color: "var(--ink2)" }}>
          Everything the agents make. Every save is kept, with who saved it.
        </p>

        {files.length === 0 ? (
          <p className="empty-quiet">No files in /shared yet.</p>
        ) : (
          <ul
            ref={listRef}
            aria-label="Files in /shared"
            className="folder-file-list"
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

      {/* Right viewer column */}
      <div className="folder-viewer">
        {activeFile ? (
          <>
            <div className="folder-viewer-head">
              <div style={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}>
                <h3 className="mono folder-viewer-title">{activeFile.path}</h3>
                <p className="folder-viewer-meta">{savedClause}</p>
              </div>

              <div className="folder-viewer-tabs">
                <button
                  type="button"
                  className="folder-mode-btn"
                  aria-pressed={effectiveMode === "read"}
                  onClick={() => setMode("read")}
                >
                  Read
                </button>
                {canDiff && (
                  <button
                    type="button"
                    className="folder-mode-btn"
                    aria-pressed={effectiveMode === "diff"}
                    onClick={() => setMode("diff")}
                  >
                    Changes since v{activeFile.latest_version - 1}
                  </button>
                )}
                <button
                  type="button"
                  className="btn-link"
                  style={{ height: 32, padding: "0 6px 0 12px" }}
                  onClick={() => onOpenFolderFocus(activeFile.path)}
                >
                  History,{" "}
                  {activeFile.version_count === 1
                    ? "1 version"
                    : `${activeFile.version_count} versions`}
                  <ChevronRightIcon size={14} />
                </button>
              </div>
            </div>

            <SharedFilePreview
              file={activeFile}
              content={content}
              diff={diff}
              mode={effectiveMode}
              networkMode={networkMode}
              loading={loading}
              error={error}
            />
          </>
        ) : (
          <div className="empty-quiet" style={{ paddingTop: 12 }}>
            Files created or edited in /shared appear here with full version
            history.
          </div>
        )}
      </div>
    </section>
  );
}
