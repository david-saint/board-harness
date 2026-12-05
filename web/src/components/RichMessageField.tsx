import { useMemo, useRef } from "react";
import type { KeyboardEvent, RefObject } from "react";

interface RichMessageFieldProps {
  id: string;
  value: string;
  onChange: (next: string) => void;
  onSubmit: () => void;
  placeholder: string;
  disabled?: boolean;
  minRows?: 1 | 3;
  validMentions?: readonly string[];
  textareaRef?: RefObject<HTMLTextAreaElement | null>;
}

const LIVE_MENTION_RE = /(?<![\w])@([a-zA-Z0-9_-]+)(?![\w-])/g;

interface HighlightSegment {
  text: string;
  kind: "plain" | "mention" | "mention-user";
}

function segmentMentions(
  value: string,
  validSet: ReadonlySet<string>,
): HighlightSegment[] {
  if (!value) return [];
  const out: HighlightSegment[] = [];
  let cursor = 0;

  for (const match of value.matchAll(LIVE_MENTION_RE)) {
    const start = match.index ?? 0;
    const raw = match[0];
    const target = match[1].toLowerCase();

    if (start > cursor) {
      out.push({ text: value.slice(cursor, start), kind: "plain" });
    }
    if (validSet.has(target)) {
      out.push({
        text: raw,
        kind: target === "user" ? "mention-user" : "mention",
      });
    } else {
      out.push({ text: raw, kind: "plain" });
    }
    cursor = start + raw.length;
  }

  if (cursor < value.length) {
    out.push({ text: value.slice(cursor), kind: "plain" });
  }
  return out;
}

/**
 * Paper message field inside a `--bg3` tray.
 * - Auto-grows vertically with content via CSS grid overlay.
 * - Renders live post-style `@mention` tags behind the caret with subpixel-aligned metrics.
 * - Return sends; Shift+Return inserts a newline.
 */
export function RichMessageField({
  id,
  value,
  onChange,
  onSubmit,
  placeholder,
  disabled = false,
  minRows = 3,
  validMentions = [],
  textareaRef,
}: RichMessageFieldProps) {
  const internalRef = useRef<HTMLTextAreaElement | null>(null);
  const resolvedRef = textareaRef ?? internalRef;
  const backdropRef = useRef<HTMLDivElement | null>(null);

  const validSet = useMemo(() => {
    const set = new Set<string>(["all", "user"]);
    for (const name of validMentions) {
      set.add(name.toLowerCase());
    }
    return set;
  }, [validMentions]);

  const segments = useMemo(
    () => segmentMentions(value, validSet),
    [value, validSet],
  );

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.nativeEvent.isComposing) return;
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (!disabled && value.trim().length > 0) {
        onSubmit();
      }
    }
  };

  const handleScroll = () => {
    const ta = resolvedRef.current;
    const bd = backdropRef.current;
    if (ta && bd) {
      bd.scrollTop = ta.scrollTop;
    }
  };

  const hasText = value.length > 0;
  const isExpanded = value.includes("\n") || value.length > 42;

  return (
    <div
      className={`msg-field-wrap${minRows === 1 ? " is-single" : " is-multi"}${hasText ? " has-text" : ""}${isExpanded ? " is-expanded" : ""}${disabled ? " is-disabled" : ""}`}
    >
      <div ref={backdropRef} className="msg-field-backdrop" aria-hidden="true">
        {value.length === 0 ? (
          <span className="msg-field-placeholder">{placeholder}</span>
        ) : (
          <>
            {segments.map((seg, idx) =>
              seg.kind === "plain" ? (
                <span key={idx}>{seg.text}</span>
              ) : (
                <mark
                  key={idx}
                  className={`msg-field-mention${seg.kind === "mention-user" ? " is-user" : ""}`}
                >
                  {seg.text}
                </mark>
              ),
            )}
            {/* Trailing zero-width space preserves empty trailing newline height in grid mirror */}
            {value.endsWith("\n") ? "\u200b" : ""}
          </>
        )}
      </div>

      <textarea
        ref={resolvedRef}
        id={id}
        rows={minRows}
        value={value}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={handleKeyDown}
        onScroll={handleScroll}
        placeholder={placeholder}
        className="msg-field-input"
      />
    </div>
  );
}
