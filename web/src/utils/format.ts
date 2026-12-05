import { marked } from "marked";
import type { ProviderRoute, SharedFileView, SpendTotals } from "../api/types";

/** Format ISO-8601 timestamp as local HH:MM (24-hour, matching design mockups). */
export function formatTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const hh = String(date.getHours()).padStart(2, "0");
  const mm = String(date.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

/** Format duration between `sinceIso` and `nowMs` in calm Desks prose ("1 h 38 m", "3 m 12 s", "17 m"). */
export function formatDuration(
  sinceIso: string | null | undefined,
  nowMs: number,
  options: { includeSeconds?: boolean } = {},
): string {
  if (!sinceIso) return "0 m";
  const startMs = Date.parse(sinceIso);
  if (Number.isNaN(startMs)) return "0 m";
  const totalSec = Math.max(0, Math.floor((nowMs - startMs) / 1000));
  const hours = Math.floor(totalSec / 3600);
  const mins = Math.floor((totalSec % 3600) / 60);
  const secs = totalSec % 60;

  if (hours > 0) {
    return `${hours} h ${mins} m`;
  }
  if (options.includeSeconds) {
    if (mins > 0) return `${mins} m ${secs} s`;
    return `${secs} s`;
  }
  if (mins > 0) return `${mins} m`;
  return "< 1 m";
}

/** Format dollar spend ("$8.03", "$0.00"). */
export function formatUsd(amount: number): string {
  const safe = Number.isFinite(amount) ? Math.max(0, amount) : 0;
  return `$${safe.toFixed(2)}`;
}

/** Format per-agent spend display respecting `cost_known`. */
export function formatAgentSpend(spend: SpendTotals): {
  label: string;
  title: string;
} {
  const totalTokens =
    spend.input_tokens +
    spend.cached_input_tokens +
    spend.cache_write_tokens +
    spend.output_tokens +
    spend.reasoning_tokens;
  const tokenSummary = `${totalTokens.toLocaleString()} tokens (${spend.input_tokens.toLocaleString()} in, ${spend.output_tokens.toLocaleString()} out${spend.reasoning_tokens > 0 ? `, ${spend.reasoning_tokens.toLocaleString()} reasoning` : ""})`;
  if (!spend.cost_known && spend.cost_usd === 0) {
    return {
      label: "cost unknown",
      title: `Model pricing unknown · ${tokenSummary}`,
    };
  }
  return {
    label: formatUsd(spend.cost_usd),
    title: spend.cost_known
      ? tokenSummary
      : `Partial cost (some calls unpriced) · ${tokenSummary}`,
  };
}

export function formatProviderLabel(route: ProviderRoute): string {
  switch (route) {
    case "anthropic":
      return "Anthropic";
    case "gemini":
      return "Google";
    case "openrouter":
      return "OpenRouter";
  }
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

/**
 * Format attribution metadata for a shared file version or file list row.
 * - Unattributed out-of-command edits (`author === null && !ambiguous`): omit author completely.
 * - Ambiguous overlapping commands (`ambiguous === true`): label cleanly as "ambiguous".
 * - Known author: show author name.
 */
export function formatSharedAuthorMeta(
  author: string | null,
  ambiguous: boolean,
): string | null {
  if (ambiguous) return "ambiguous";
  if (author) return author;
  return null;
}

export function formatSharedSavedClause(
  versionNum: number,
  author: string | null,
  ambiguous: boolean,
  createdAt: string,
): string {
  const time = formatTime(createdAt);
  const timePart = time ? ` at ${time}` : "";
  if (ambiguous) {
    return `v${versionNum} · saved (ambiguous)${timePart}`;
  }
  if (author) {
    return `v${versionNum} · saved by ${author}${timePart}`;
  }
  return `v${versionNum} · saved${timePart}`;
}

export function formatSharedHunkLabel(
  prefix: "Added" | "Changed" | "Removed",
  versionNum: number,
  author: string | null,
  ambiguous: boolean,
): string {
  if (ambiguous) return `${prefix} in v${versionNum} (ambiguous)`;
  if (author) return `${prefix} in v${versionNum} by ${author}`;
  return `${prefix} in v${versionNum}`;
}

export function extractProgressPercent(output: string): number | null {
  if (!output) return null;
  // Match pytest-style `[ 61%]` or progress `61%` on the tail lines
  const lines = output.trimEnd().split("\n");
  for (let i = lines.length - 1; i >= Math.max(0, lines.length - 6); i--) {
    const bracketMatch = lines[i].match(/\[\s*(\d{1,3})%\s*\]/);
    if (bracketMatch) {
      const pct = Number.parseInt(bracketMatch[1], 10);
      if (pct >= 0 && pct <= 100) return pct;
    }
  }
  return null;
}

/**
 * Parse a board post body into structured segments:
 * - fenced code blocks (``` or ~~~, >= 3 chars)
 * - blockquote lines (`> ...`) — mentions inside are NOT highlighted per SPEC.md
 * - normal prose paragraphs with inline `@mention` tags and inline mono paths/backticks
 */
export type PostBlock =
  | { kind: "code"; lang: string; content: string }
  | { kind: "quote"; lines: string[] }
  | { kind: "paragraph"; tokens: InlineToken[] };

export type InlineToken =
  | { kind: "text"; value: string }
  | { kind: "mention"; raw: string; target: string; isUser: boolean }
  | { kind: "mono"; value: string };

const FENCE_OPEN_RE = /^([`~]{3,})(.*)$/;
const MENTION_OR_PATH_RE =
  /(`[^`\n]+`)|((?<![\w])@[a-zA-Z0-9_-]+(?![\w-]))|((?:\/shared\/[A-Za-z0-9._/-]+)|(?:[A-Za-z0-9_.-]+\/[A-Za-z0-9._/-]+(?:\.[A-Za-z0-9]+)?))/g;

function tokenizeInline(
  text: string,
  validMentions: ReadonlySet<string>,
): InlineToken[] {
  const tokens: InlineToken[] = [];
  let cursor = 0;

  for (const match of text.matchAll(MENTION_OR_PATH_RE)) {
    const start = match.index ?? 0;
    const raw = match[0];

    if (start > cursor) {
      tokens.push({ kind: "text", value: text.slice(cursor, start) });
    }

    if (match[1]) {
      // Backtick inline code
      tokens.push({ kind: "mono", value: raw.slice(1, -1) });
    } else if (match[2]) {
      // @mention candidate
      const target = raw.slice(1).toLowerCase();
      if (validMentions.has(target)) {
        tokens.push({
          kind: "mention",
          raw,
          target,
          isUser: target === "user",
        });
      } else {
        tokens.push({ kind: "text", value: raw });
      }
    } else if (match[3]) {
      // Strip trailing punctuation often attached to paths in prose
      const trimmed = raw.replace(/[.,;:!?)]+$/, "");
      const trailing = raw.slice(trimmed.length);
      if (trimmed.length > 0 && !trimmed.startsWith("http")) {
        tokens.push({ kind: "mono", value: trimmed });
      } else {
        tokens.push({ kind: "text", value: trimmed });
      }
      if (trailing) {
        tokens.push({ kind: "text", value: trailing });
      }
    }

    cursor = start + raw.length;
  }

  if (cursor < text.length) {
    tokens.push({ kind: "text", value: text.slice(cursor) });
  }

  return tokens;
}

export function parsePostBody(
  body: string,
  agentNames: readonly string[],
): PostBlock[] {
  const validMentions = new Set<string>(["all", "user"]);
  for (const name of agentNames) {
    validMentions.add(name.toLowerCase());
  }

  const lines = body.replace(/\r\n/g, "\n").split("\n");
  const blocks: PostBlock[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    // Skip empty lines between blocks
    if (line.trim() === "") {
      i += 1;
      continue;
    }

    // Fenced code block
    const fenceMatch = line.match(FENCE_OPEN_RE);
    if (fenceMatch) {
      const fenceMarker = fenceMatch[1];
      const fenceChar = fenceMarker[0];
      const fenceLen = fenceMarker.length;
      const lang = fenceMatch[2].trim();
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length) {
        const closeLine = lines[i];
        const closeRe = new RegExp(`^${fenceChar}{${fenceLen},}\\s*$`);
        if (closeRe.test(closeLine)) {
          i += 1;
          break;
        }
        codeLines.push(closeLine);
        i += 1;
      }
      blocks.push({ kind: "code", lang, content: codeLines.join("\n") });
      continue;
    }

    // Blockquote lines
    if (/^\s*>/.test(line)) {
      const quoteLines: string[] = [];
      while (i < lines.length && /^\s*>/.test(lines[i])) {
        quoteLines.push(lines[i].replace(/^\s*>\s?/, ""));
        i += 1;
      }
      blocks.push({ kind: "quote", lines: quoteLines });
      continue;
    }

    // Regular paragraph lines
    const paraLines: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !FENCE_OPEN_RE.test(lines[i]) &&
      !/^\s*>/.test(lines[i])
    ) {
      paraLines.push(lines[i]);
      i += 1;
    }
    const paraText = paraLines.join("\n");
    blocks.push({
      kind: "paragraph",
      tokens: tokenizeInline(paraText, validMentions),
    });
  }

  return blocks;
}

/**
 * Find shared files referenced by a post (combining `post.referenced_files`
 * and `/shared/<path>` references found in body that match known shared files).
 */
export function resolveReferencedFiles(
  referencedFiles: readonly string[],
  body: string,
  sharedFiles: readonly SharedFileView[],
): SharedFileView[] {
  const byPath = new Map<string, SharedFileView>();
  for (const file of sharedFiles) {
    byPath.set(file.path, file);
  }

  const seen = new Set<string>();
  const resolved: SharedFileView[] = [];

  const tryAdd = (rawPath: string) => {
    const norm = rawPath.replace(/^\/shared\//, "").replace(/^\/+/, "");
    if (!norm || seen.has(norm)) return;
    const match = byPath.get(norm);
    if (match) {
      seen.add(norm);
      resolved.push(match);
    }
  };

  for (const ref of referencedFiles) {
    tryAdd(ref);
  }

  for (const m of body.matchAll(/\/shared\/([A-Za-z0-9._/-]+)/g)) {
    const clean = m[1].replace(/[.,;:!?)]+$/, "");
    tryAdd(clean);
  }

  return resolved;
}

function escapeHtml(raw: string): string {
  return raw
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function isSafeUrl(href: string | null | undefined): boolean {
  if (!href) return false;
  const trimmed = href.trim().toLowerCase();
  if (
    trimmed.startsWith("javascript:") ||
    trimmed.startsWith("data:") ||
    trimmed.startsWith("vbscript:")
  ) {
    return false;
  }
  return true;
}

const safeRenderer = new marked.Renderer();
safeRenderer.html = ({ text }) => escapeHtml(text);
safeRenderer.link = ({ href, title, tokens }) => {
  const label = marked.Parser.parseInline(tokens);
  if (!isSafeUrl(href)) {
    return label;
  }
  const safeHref = escapeHtml(href ?? "#");
  const titleAttr = title ? ` title="${escapeHtml(title)}"` : "";
  return `<a href="${safeHref}"${titleAttr} target="_blank" rel="noopener noreferrer">${label}</a>`;
};
safeRenderer.image = ({ href, title, text }) => {
  const alt = escapeHtml(text || "");
  if (!isSafeUrl(href)) return alt;
  const safeHref = escapeHtml(href ?? "");
  const titleAttr = title ? ` title="${escapeHtml(title)}"` : "";
  return `<img src="${safeHref}" alt="${alt}"${titleAttr} />`;
};

/** Safely render Markdown to HTML with raw HTML escaped and unsafe URLs blocked. */
export function renderSafeMarkdown(markdown: string): string {
  const result = marked.parse(markdown, {
    async: false,
    gfm: true,
    breaks: false,
    renderer: safeRenderer,
  });
  return typeof result === "string" ? result : "";
}

export function isMarkdownPath(path: string): boolean {
  const lower = path.toLowerCase();
  return lower.endsWith(".md") || lower.endsWith(".markdown");
}

export function isDiffPath(path: string): boolean {
  const lower = path.toLowerCase();
  return lower.endsWith(".diff") || lower.endsWith(".patch");
}
