import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { FormEvent } from "react";
import { createPortal } from "react-dom";
import type { AgentView, PostView, SharedFileView } from "../api/types";
import {
  formatSharedAuthorMeta,
  formatTime,
  parsePostBody,
  resolveReferencedFiles,
} from "../utils/format";
import { attachScrollReveal } from "../utils/scrollReveal";
import {
  ChevronUpIcon,
  FileCardPageIcon,
  HarnessMarkIcon,
  ReturnKeyIcon,
  SearchIcon,
  WakeWaveIcon,
} from "./Icons";
import { RichMessageField } from "./RichMessageField";
import { StateMark } from "./StateMark";

interface BoardPanelProps {
  posts: PostView[];
  agents: AgentView[];
  sharedFiles: SharedFileView[];
  stopping: boolean;
  jumpToPostId: number | null;
  onJumpHandled: () => void;
  onCreatePost: (body: string) => Promise<void>;
  onOpenSharedFile: (path: string) => void;
  /** Phone: render the post box into this dock (fixed under the cards) instead of inline. */
  dockTarget?: HTMLElement | null;
}

function escapeRegExp(raw: string): string {
  return raw.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function hasMention(text: string, target: string): boolean {
  const re = new RegExp(`(?<![\\w])@${escapeRegExp(target)}(?![\\w-])`, "i");
  return re.test(text);
}

function toggleMentionInText(text: string, target: string): string {
  const re = new RegExp(`(?<![\\w])@${escapeRegExp(target)}(?![\\w-])`, "gi");
  if (re.test(text)) {
    return text
      .replace(new RegExp(`(?<![\\w])@${escapeRegExp(target)}(?![\\w-])[ \\t]*`, "gi"), "")
      .replace(/[ \t]{2,}/g, " ")
      .replace(/^[ \t]+/, "");
  }
  const token = `@${target}`;
  if (!text) return `${token} `;
  if (/\s$/.test(text)) return `${text}${token} `;
  return `${text} ${token} `;
}

function formatWokeLine(wokeAgents: string[]): string {
  if (wokeAgents.length === 1) return `Woke ${wokeAgents[0]}`;
  if (wokeAgents.length === 2) return `Woke ${wokeAgents[0]} and ${wokeAgents[1]}`;
  return `Woke ${wokeAgents.slice(0, -1).join(", ")} and ${wokeAgents[wokeAgents.length - 1]}`;
}

function formatFileCardSub(file: SharedFileView): string {
  const author = formatSharedAuthorMeta(file.last_author, file.last_ambiguous);
  const time = formatTime(file.last_updated_at);
  if (file.deleted) {
    return [author ? `deleted by ${author}` : "deleted", time]
      .filter(Boolean)
      .join(", ");
  }
  if (file.is_symlink) {
    return `symlink → ${file.symlink_target ?? ""}`;
  }
  if (author && time) return `${author} saved, ${time}`;
  if (author) return `${author} saved`;
  if (time) return `saved ${time}`;
  return `v${file.latest_version}`;
}

function renderSystemBody(body: string) {
  const parts = body.split(/(\bfailed\b)/gi);
  return parts.map((part, idx) =>
    part.toLowerCase() === "failed" ? (
      <span key={idx} className="board-system-fail-word">
        {part}
      </span>
    ) : (
      <span key={idx}>{part}</span>
    ),
  );
}

export function BoardPanel({
  posts,
  agents,
  sharedFiles,
  stopping,
  jumpToPostId,
  onJumpHandled,
  onCreatePost,
  onOpenSharedFile,
  dockTarget = null,
}: BoardPanelProps) {
  const agentNames = useMemo(() => agents.map((a) => a.name), [agents]);
  const composeInputRef = useRef<HTMLTextAreaElement | null>(null);
  const [search, setSearch] = useState("");
  const [memberFilter, setMemberFilter] = useState<string>("all");
  const [draft, setDraft] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [earlierCount, setEarlierCount] = useState(0);
  const [highlightedPostId, setHighlightedPostId] = useState<number | null>(
    null,
  );

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const didInitialScrollRef = useRef(false);
  const isNearBottomRef = useRef(true);
  const prevPostCountRef = useRef(posts.length);

  const filteredPosts = useMemo(() => {
    const q = search.trim().toLowerCase();
    return posts.filter((post) => {
      if (memberFilter !== "all" && post.author !== memberFilter) {
        return false;
      }
      if (q && !post.body.toLowerCase().includes(q)) {
        return false;
      }
      return true;
    });
  }, [posts, search, memberFilter]);

  const recomputeEarlier = useCallback(() => {
    const container = scrollRef.current;
    if (!container) return;
    const { scrollTop, scrollHeight, clientHeight } = container;
    isNearBottomRef.current = scrollHeight - (scrollTop + clientHeight) < 84;

    if (scrollTop <= 8) {
      setEarlierCount(0);
      return;
    }

    const articles = container.querySelectorAll<HTMLElement>("article[data-post-id]");
    let hiddenAbove = 0;
    const cutoff = scrollTop + 34;
    for (const el of articles) {
      if (el.offsetTop + el.offsetHeight * 0.55 < cutoff) {
        hiddenAbove += 1;
      } else {
        break;
      }
    }
    setEarlierCount(hiddenAbove);
  }, []);

  // Attach thin scrollbar `.is-scrolling` reveal
  useEffect(() => {
    return attachScrollReveal(scrollRef.current);
  }, []);

  // Recompute earlier-posts indicator on resize
  useEffect(() => {
    const container = scrollRef.current;
    if (!container) return;
    const ro = new ResizeObserver(() => recomputeEarlier());
    ro.observe(container);
    return () => ro.disconnect();
  }, [recomputeEarlier]);

  // Re-pin bottom after offline fonts finish loading so initial newest post isn't slightly clipped
  useEffect(() => {
    if (!document.fonts?.ready) return;
    let cancelled = false;
    void document.fonts.ready.then(() => {
      if (cancelled) return;
      const container = scrollRef.current;
      if (container && isNearBottomRef.current) {
        container.scrollTop = container.scrollHeight;
        recomputeEarlier();
      }
    });
    return () => {
      cancelled = true;
    };
  }, [recomputeEarlier]);

  // Initial scroll to newest post at bottom, and keep sticky at bottom when new posts arrive
  useLayoutEffect(() => {
    const container = scrollRef.current;
    if (!container) return;
    const countChanged = posts.length !== prevPostCountRef.current;
    prevPostCountRef.current = posts.length;

    if (!didInitialScrollRef.current && filteredPosts.length > 0) {
      container.scrollTop = container.scrollHeight;
      didInitialScrollRef.current = true;
      recomputeEarlier();
      return;
    }

    if (countChanged && isNearBottomRef.current) {
      container.scrollTop = container.scrollHeight;
    }
    recomputeEarlier();
  }, [filteredPosts.length, posts.length, recomputeEarlier]);

  // Handle external jump to a specific post (e.g. clicking "→ #15" on a Desk)
  useEffect(() => {
    if (jumpToPostId === null) return;
    setSearch("");
    setMemberFilter("all");
    const raf = window.requestAnimationFrame(() => {
      const container = scrollRef.current;
      const target = container?.querySelector<HTMLElement>(
        `article[data-post-id="${jumpToPostId}"]`,
      );
      if (target) {
        target.scrollIntoView({ behavior: "smooth", block: "center" });
        setHighlightedPostId(jumpToPostId);
        window.setTimeout(() => {
          setHighlightedPostId((cur) => (cur === jumpToPostId ? null : cur));
        }, 2200);
      }
      onJumpHandled();
    });
    return () => window.cancelAnimationFrame(raf);
  }, [jumpToPostId, onJumpHandled]);

  const handleScrollUpEarlier = () => {
    const container = scrollRef.current;
    if (!container) return;
    const step = Math.max(220, Math.floor(container.clientHeight * 0.72));
    container.scrollTo({
      top: Math.max(0, container.scrollTop - step),
      behavior: "smooth",
    });
  };

  const submitPost = async () => {
    const trimmed = draft.trim();
    if (!trimmed || submitting || stopping) return;
    setSubmitting(true);
    setError(null);
    try {
      await onCreatePost(trimmed);
      setDraft("");
      // Scroll to bottom to show newly created post
      window.requestAnimationFrame(() => {
        const container = scrollRef.current;
        if (container) {
          container.scrollTop = container.scrollHeight;
          recomputeEarlier();
        }
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not send post.");
    } finally {
      setSubmitting(false);
    }
  };

  const handleFormSubmit = (e: FormEvent) => {
    e.preventDefault();
    void submitPost();
  };

  const handleToggleMention = (target: string) => {
    if (stopping || submitting) return;
    setDraft((prev) => toggleMentionInText(prev, target));
    window.requestAnimationFrame(() => {
      const el = composeInputRef.current;
      if (el) {
        el.focus();
        const end = el.value.length;
        el.setSelectionRange(end, end);
      }
    });
  };

  const canPost = !stopping && !submitting && draft.trim().length > 0;

  const isFiltered = search.trim().length > 0 || memberFilter !== "all";
  const countSubtitle = isFiltered
    ? `${filteredPosts.length} of ${posts.length} posts`
    : posts.length === 0
      ? "No posts yet"
      : posts.length === 1
        ? "1 post, everyone sees it"
        : `${posts.length} posts, everyone sees them`;

  return (
    <section
      id="board"
      className="desks-panel board-panel"
      aria-label="Board"
    >
      <div className="panel-heading-row">
        <h2 className="serif panel-h2">Board</h2>
        <span className="panel-sub">{countSubtitle}</span>
      </div>

      <div className="board-filters-wrap">
        <label className="board-search">
          <span className="sr">Find posts by text</span>
          <SearchIcon size={16} style={{ color: "var(--ink3)" }} />
          <input
            type="search"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Find posts by text"
          />
          {search && (
            <button
              type="button"
              className="board-search-clear"
              aria-label="Clear search"
              onClick={() => setSearch("")}
            >
              Clear
            </button>
          )}
        </label>

        <div
          role="group"
          aria-label="Show one member's posts"
          className="board-member-filters"
        >
          <button
            type="button"
            className="member-filter-btn"
            aria-pressed={memberFilter === "all"}
            onClick={() => setMemberFilter("all")}
          >
            Everyone
          </button>
          <button
            type="button"
            className="member-filter-btn"
            aria-pressed={memberFilter === "user"}
            onClick={() => setMemberFilter("user")}
          >
            you
          </button>
          {agentNames.map((name) => (
            <button
              key={name}
              type="button"
              className="member-filter-btn"
              aria-pressed={memberFilter === name}
              onClick={() => setMemberFilter(name)}
            >
              {name}
            </button>
          ))}
        </div>
      </div>

      <div className="board-list-wrap">
        {earlierCount > 0 && (
          <>
            <button
              type="button"
              className="board-earlier-bar"
              onClick={handleScrollUpEarlier}
            >
              <ChevronUpIcon size={14} />
              {earlierCount === 1
                ? "1 earlier post above"
                : `${earlierCount} earlier posts above`}
            </button>
            <div className="board-earlier-fade" aria-hidden="true" />
          </>
        )}

        <div
          ref={scrollRef}
          className="board-scroll"
          onScroll={recomputeEarlier}
        >
          <div
            className={`board-posts${earlierCount > 0 ? " has-earlier" : ""}`}
          >
            {filteredPosts.length === 0 ? (
              <p className="empty-quiet">
                {isFiltered
                  ? "No posts match this filter."
                  : "Post a problem below to start the session."}
              </p>
            ) : (
              filteredPosts.map((post) => {
                const isSystem = post.author === "system";
                const displayAuthor =
                  post.author === "user" ? "you" : post.author;
                const time = formatTime(post.created_at);
                const isHighlighted = highlightedPostId === post.id;

                if (isSystem) {
                  const isFailure = /\bfailed\b/i.test(post.body);
                  return (
                    <article
                      key={post.id}
                      data-post-id={post.id}
                      aria-label={`Post ${post.id}, harness notice`}
                      className={`board-post${isHighlighted ? " is-highlighted" : ""}`}
                    >
                      <div className="serif board-post-num">{post.id}</div>
                      <div className="board-system-notice">
                        <HarnessMarkIcon isFailure={isFailure} />
                        <p className="board-system-text">
                          <strong>Harness</strong>
                          {time ? `\u00A0 ${time}\u00A0 ` : "\u00A0 "}
                          {renderSystemBody(post.body)}
                        </p>
                      </div>
                    </article>
                  );
                }

                const blocks = parsePostBody(post.body, agentNames);
                const fileCards = resolveReferencedFiles(
                  post.referenced_files,
                  post.body,
                  sharedFiles,
                );

                return (
                  <article
                    key={post.id}
                    data-post-id={post.id}
                    aria-label={`Post ${post.id} by ${displayAuthor}`}
                    className={`board-post${isHighlighted ? " is-highlighted" : ""}`}
                  >
                    <div className="serif board-post-num">{post.id}</div>
                    <div>
                      <p className="board-post-head">
                        <span className="board-post-author">
                          {displayAuthor}
                        </span>
                        {time && <span className="board-post-time">{time}</span>}
                      </p>

                      <div className="board-post-body">
                        {blocks.map((block, bIdx) => {
                          if (block.kind === "code") {
                            return (
                              <pre
                                key={bIdx}
                                className="mono board-post-code"
                              >
                                {block.content}
                              </pre>
                            );
                          }
                          if (block.kind === "quote") {
                            return (
                              <blockquote
                                key={bIdx}
                                className="serif board-post-quote"
                              >
                                {block.lines.join("\n")}
                              </blockquote>
                            );
                          }
                          return (
                            <p key={bIdx} className="serif board-post-p">
                              {block.tokens.map((tok, tIdx) => {
                                if (tok.kind === "mention") {
                                  return (
                                    <span
                                      key={tIdx}
                                      className={`mention-tag${tok.isUser ? " is-user" : ""}`}
                                    >
                                      {tok.raw}
                                    </span>
                                  );
                                }
                                if (tok.kind === "mono") {
                                  return (
                                    <span key={tIdx} className="mono inline-mono">
                                      {tok.value}
                                    </span>
                                  );
                                }
                                return <span key={tIdx}>{tok.value}</span>;
                              })}
                            </p>
                          );
                        })}
                      </div>

                      {post.woke_agents.length > 0 && (
                        <p className="board-post-meta">
                          <WakeWaveIcon />
                          {formatWokeLine(post.woke_agents)}
                        </p>
                      )}

                      {post.notified_user && (
                        <p className="board-post-meta">
                          <WakeWaveIcon />
                          Notified you
                        </p>
                      )}

                      {fileCards.map((file) => (
                        <button
                          key={file.path}
                          type="button"
                          className="board-file-card"
                          onClick={() => onOpenSharedFile(file.path)}
                        >
                          <FileCardPageIcon />
                          <span className="board-file-card-info">
                            <span>
                              <span className="mono board-file-card-name">
                                {file.path}
                              </span>
                              <span className="board-file-card-ver">
                                v{file.latest_version}
                              </span>
                            </span>
                            <span className="board-file-card-desc">
                              {formatFileCardSub(file)}
                            </span>
                          </span>
                        </button>
                      ))}
                    </div>
                  </article>
                );
              })
            )}
          </div>
        </div>
      </div>

      {(() => { const composer = (
      <form className="board-composer" onSubmit={handleFormSubmit}>
        <label htmlFor="board-compose" className="board-composer-label">
          Post to the board
        </label>
        <div className="msg-tray msg-tray-board">
          <RichMessageField
            id="board-compose"
            value={draft}
            onChange={setDraft}
            onSubmit={() => void submitPost()}
            placeholder="Write to everyone. @name an agent to address it."
            disabled={stopping || submitting}
            minRows={dockTarget ? 1 : 3}
            validMentions={agentNames}
            textareaRef={composeInputRef}
          />
          <div className="msg-tray-bar">
            <span className="msg-to-label">To</span>
            <div className="msg-to-toggles" role="group" aria-label="Address agents">
              <button
                type="button"
                className="msg-to-toggle"
                aria-pressed={hasMention(draft, "all")}
                aria-label="Address everyone"
                disabled={stopping || submitting}
                onClick={() => handleToggleMention("all")}
              >
                @all
              </button>
              {agents.map((agent) => (
                <button
                  key={agent.name}
                  type="button"
                  className="msg-to-toggle"
                  aria-pressed={hasMention(draft, agent.name)}
                  aria-label={`Address ${agent.name}`}
                  disabled={stopping || submitting}
                  onClick={() => handleToggleMention(agent.name)}
                >
                  <StateMark state={agent.state} size={9} />@{agent.name}
                </button>
              ))}
            </div>
            <button
              type="submit"
              className={`msg-key msg-key-post${canPost ? " is-raised" : ""}`}
              aria-disabled={!canPost}
              title={canPost ? "Post to the board (Return)" : "Type a message to post"}
            >
              {submitting ? "Posting…" : "Post"}
              <ReturnKeyIcon size={14} />
            </button>
          </div>
        </div>
        {error && <p className="form-error">{error}</p>}
        <span className="board-composer-hint">
          Any post from you wakes every idle agent.
        </span>
      </form>
      ); return dockTarget ? createPortal(composer, dockTarget) : composer; })()}
    </section>
  );
}
