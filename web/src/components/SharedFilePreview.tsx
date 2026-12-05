import { useEffect, useRef, useState } from "react";
import type {
  NetworkMode,
  SharedDiffHunk,
  SharedDiffView,
  SharedFileContentView,
  SharedFileView,
} from "../api/types";
import {
  formatBytes,
  formatSharedHunkLabel,
  isDiffPath,
  isMarkdownPath,
  renderSafeMarkdown,
} from "../utils/format";
import { attachScrollReveal } from "../utils/scrollReveal";
import { ChevronDownIcon, ChevronUpIcon, SymlinkIcon } from "./Icons";

interface SharedFilePreviewProps {
  file: SharedFileView | null;
  content: SharedFileContentView | null;
  diff: SharedDiffView | null;
  mode: "read" | "diff";
  networkMode: NetworkMode;
  loading: boolean;
  error: string | null;
  isFocus?: boolean;
}

function renderUnifiedDiffLines(unified: string) {
  return unified.split("\n").map((line, i) => {
    if (line.startsWith("+") && !line.startsWith("+++")) {
      return (
        <span key={i} className="code-diff-line-add">
          {line}
        </span>
      );
    }
    if (line.startsWith("-") && !line.startsWith("---")) {
      return (
        <span key={i} className="code-diff-line-del">
          {line}
        </span>
      );
    }
    if (line.startsWith("@@")) {
      return (
        <span key={i} className="code-diff-line-hunk">
          {line}
        </span>
      );
    }
    return (
      <span key={i} style={{ display: "block" }}>
        {line || " "}
      </span>
    );
  });
}

function renderHunkBody(
  text: string,
  markdown: boolean,
  allowRemoteImages: boolean,
) {
  if (markdown) {
    return (
      <div
        className="md-content"
        dangerouslySetInnerHTML={{
          __html: renderSafeMarkdown(text, { allowRemoteImages }),
        }}
      />
    );
  }
  return (
    <pre className="mono" style={{ fontSize: 12.5, lineHeight: 1.6 }}>
      {text}
    </pre>
  );
}

interface FoldedHunkGroup {
  kind: "unchanged-group" | "single";
  hunks: SharedDiffHunk[];
  key: string;
}

function groupHunks(hunks: SharedDiffHunk[]): FoldedHunkGroup[] {
  const out: FoldedHunkGroup[] = [];
  let i = 0;
  while (i < hunks.length) {
    if (hunks[i].kind === "unchanged") {
      const start = i;
      const run: SharedDiffHunk[] = [];
      while (i < hunks.length && hunks[i].kind === "unchanged") {
        run.push(hunks[i]);
        i += 1;
      }
      out.push({ kind: "unchanged-group", hunks: run, key: `u-${start}` });
    } else {
      out.push({ kind: "single", hunks: [hunks[i]], key: `h-${i}` });
      i += 1;
    }
  }
  return out;
}

export function SharedFilePreview({
  file,
  content,
  diff,
  mode,
  networkMode,
  loading,
  error,
  isFocus = false,
}: SharedFilePreviewProps) {
  const allowRemoteImages = networkMode === "open";
  const [expandedUnchanged, setExpandedUnchanged] = useState<Set<string>>(
    () => new Set(),
  );
  const articleRef = useRef<HTMLElement | null>(null);

  useEffect(() => attachScrollReveal(articleRef.current), []);

  useEffect(() => {
    setExpandedUnchanged(new Set());
  }, [file?.path, mode, diff?.from_version, diff?.to_version]);

  if (!file) {
    return (
      <div className="empty-quiet" style={{ paddingTop: 12 }}>
        Select a file from `/shared` to preview it here.
      </div>
    );
  }

  const matchedContent = content && content.path === file.path ? content : null;
  const matchedDiff = diff && diff.path === file.path ? diff : null;

  if (loading && !matchedContent && !matchedDiff) {
    return (
      <div className="empty-quiet" style={{ paddingTop: 12 }}>
        Loading {file.path}…
      </div>
    );
  }

  if (error) {
    return (
      <p className="form-error" style={{ paddingTop: 8 }}>
        {error}
      </p>
    );
  }

  const isSymlink = matchedContent?.is_symlink ?? file.is_symlink;
  const symlinkTarget = matchedContent?.symlink_target ?? file.symlink_target;
  if (isSymlink) {
    return (
      <article
        ref={articleRef}
        className={`folder-article${isFocus ? " is-focus" : ""}`}
      >
        <div className="symlink-notice">
          <p
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              fontSize: 14,
              fontWeight: 600,
              color: "var(--ink)",
            }}
          >
            <SymlinkIcon size={15} />
            Symbolic link
          </p>
          <p className="mono" style={{ fontSize: 13.5, color: "var(--ink2)" }}>
            {file.path} → {symlinkTarget || "(unknown target)"}
          </p>
          <p style={{ fontSize: 13, color: "var(--ink3)" }}>
            Symlinks in /shared are never dereferenced by the harness. Only the
            link target is recorded.
          </p>
        </div>
      </article>
    );
  }

  if (matchedContent?.deleted && mode === "read") {
    return (
      <article
        ref={articleRef}
        className={`folder-article${isFocus ? " is-focus" : ""}`}
      >
        <div className="symlink-notice">
          <p style={{ fontSize: 14, fontWeight: 600, color: "var(--ink)" }}>
            Deleted in v{matchedContent.version_num}
          </p>
          <p style={{ fontSize: 13, color: "var(--ink3)" }}>
            Earlier versions remain stored in history.
          </p>
        </div>
      </article>
    );
  }

  if (matchedContent?.is_binary && mode === "read") {
    return (
      <article
        ref={articleRef}
        className={`folder-article${isFocus ? " is-focus" : ""}`}
      >
        <div className="symlink-notice">
          <p style={{ fontSize: 14, fontWeight: 600, color: "var(--ink)" }}>
            Binary file ({formatBytes(matchedContent.size_bytes)})
          </p>
          <p style={{ fontSize: 13, color: "var(--ink3)" }}>
            Binary content is stored in version history and available directly
            on your Mac.
          </p>
        </div>
      </article>
    );
  }

  const markdown = isMarkdownPath(file.path);

  if (mode === "diff" && matchedDiff) {
    const groups = groupHunks(matchedDiff.hunks);

    const toggleUnchanged = (key: string) => {
      setExpandedUnchanged((prev) => {
        const next = new Set(prev);
        if (next.has(key)) next.delete(key);
        else next.add(key);
        return next;
      });
    };

    const diffSummaryLine = matchedDiff.summary
      ? `v${matchedDiff.from_version} to v${matchedDiff.to_version}: ${matchedDiff.summary}`
      : `v${matchedDiff.from_version} to v${matchedDiff.to_version}`;

    return (
      <>
        <p className="diff-summary-line">{diffSummaryLine}</p>
        <article
          ref={articleRef}
          className={`folder-article${isFocus ? " is-focus" : ""}`}
        >
          {groups.length > 0 ? (
            groups.map((group) => {
              if (group.kind === "unchanged-group") {
                const isExpanded = expandedUnchanged.has(group.key);
                const explicitHeadings = group.hunks
                  .map((h) => h.heading.trim())
                  .filter(Boolean);
                const extractedHeadings =
                  explicitHeadings.length > 0
                    ? explicitHeadings
                    : markdown
                      ? group.hunks.flatMap((h) =>
                          h.text
                            .split("\n")
                            .map((l) => l.match(/^#{2,3}\s+(.+)$/)?.[1]?.trim() ?? "")
                            .filter(Boolean),
                        )
                      : [];
                const totalLines = group.hunks.reduce(
                  (acc, h) => acc + (h.line_count || h.text.split("\n").length),
                  0,
                );
                const foldLabel =
                  extractedHeadings.length > 0
                    ? `${extractedHeadings.length} ${extractedHeadings.length === 1 ? "section" : "sections"} unchanged: ${extractedHeadings.join(", ")}`
                    : `${totalLines} ${totalLines === 1 ? "line" : "lines"} unchanged`;

                // Show short trailing context directly if <= 3 lines and only 1 hunk without heading
                if (
                  group.hunks.length === 1 &&
                  !group.hunks[0].heading &&
                  totalLines <= 3 &&
                  !isFocus
                ) {
                  return (
                    <div key={group.key} style={{ opacity: 0.78 }}>
                      {renderHunkBody(group.hunks[0].text, markdown, allowRemoteImages)}
                    </div>
                  );
                }

                return (
                  <div
                    key={group.key}
                    style={{ display: "flex", flexDirection: "column", gap: 12 }}
                  >
                    <button
                      type="button"
                      className="diff-unchanged-toggle"
                      aria-expanded={isExpanded}
                      onClick={() => toggleUnchanged(group.key)}
                    >
                      {isExpanded ? (
                        <ChevronUpIcon size={14} />
                      ) : (
                        <ChevronDownIcon size={14} />
                      )}
                      {foldLabel}
                    </button>
                    {isExpanded &&
                      group.hunks.map((h, idx) => (
                        <div key={idx} style={{ color: "var(--ink3)" }}>
                          {renderHunkBody(h.text, markdown, allowRemoteImages)}
                        </div>
                      ))}
                  </div>
                );
              }

              const hunk = group.hunks[0];
              if (hunk.kind === "added") {
                return (
                  <section key={group.key} className="diff-hunk-added">
                    <p className="diff-hunk-label">
                      {formatSharedHunkLabel(
                        "Added",
                        matchedDiff.to_version,
                        matchedDiff.author,
                        matchedDiff.ambiguous,
                      )}
                    </p>
                    {renderHunkBody(hunk.text, markdown, allowRemoteImages)}
                  </section>
                );
              }

              if (hunk.kind === "changed") {
                return (
                  <section key={group.key} className="diff-hunk-changed">
                    <p className="diff-hunk-label">
                      {formatSharedHunkLabel(
                        "Changed",
                        matchedDiff.to_version,
                        matchedDiff.author,
                        matchedDiff.ambiguous,
                      )}
                    </p>
                    {renderHunkBody(hunk.text, markdown, allowRemoteImages)}
                  </section>
                );
              }

              return (
                <section key={group.key} className="diff-hunk-removed">
                  <p className="diff-hunk-removed-label">
                    {formatSharedHunkLabel(
                      "Removed",
                      matchedDiff.to_version,
                      matchedDiff.author,
                      matchedDiff.ambiguous,
                    )}
                  </p>
                  <pre className="mono">{hunk.text}</pre>
                </section>
              );
            })
          ) : matchedDiff.unified_diff ? (
            <pre className="mono code-preview-pre">
              {renderUnifiedDiffLines(matchedDiff.unified_diff)}
            </pre>
          ) : (
            <p className="empty-quiet">No textual differences between versions.</p>
          )}
          <p style={{ fontSize: 13, color: "var(--ink3)" }}>End of file.</p>
        </article>
      </>
    );
  }

  // Read mode
  const bodyText = matchedContent?.content ?? "";
  return (
    <article
      ref={articleRef}
      className={`folder-article${isFocus ? " is-focus" : ""}`}
    >
      {markdown ? (
        <div
          className="md-content"
          dangerouslySetInnerHTML={{
            __html: renderSafeMarkdown(bodyText, { allowRemoteImages }),
          }}
        />
      ) : isDiffPath(file.path) ? (
        <pre className="mono code-preview-pre">
          {renderUnifiedDiffLines(bodyText)}
        </pre>
      ) : (
        <pre className="mono code-preview-pre">{bodyText}</pre>
      )}
    </article>
  );
}
