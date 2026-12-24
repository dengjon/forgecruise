import { memo, useMemo } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { isSafeHttpUrl } from "./format";

export interface ChecklistSummary {
  total: number;
  checked: number;
}

const CHECKLIST_ITEM_RE = /^\s*(?:[-*+]|\d+\.)\s+\[([ xX])\]\s+/;
const FENCE_MARKER_RE = /^\s*(```+|~~~+)/;

export function sanitizeLinkUrl(rawUrl: string | null | undefined): string | null {
  if (!rawUrl) return null;
  const trimmed = rawUrl.trim();
  if (!isSafeHttpUrl(trimmed)) return null;
  return trimmed;
}

export function sanitizeImageUrl(rawUrl: string | null | undefined): string | null {
  if (!rawUrl) return null;
  const trimmed = rawUrl.trim();
  if (!isSafeHttpUrl(trimmed)) return null;
  return trimmed;
}

export function countChecklistItems(markdown: string): ChecklistSummary {
  const lines = markdown.replace(/\r\n/g, "\n").split("\n");
  let total = 0;
  let checked = 0;
  let openFenceChar: string | null = null;
  let openFenceLen = 0;

  for (const line of lines) {
    const fenceMatch = FENCE_MARKER_RE.exec(line);
    if (fenceMatch) {
      const marker = fenceMatch[1];
      const ch = marker[0];
      if (openFenceChar === null) {
        openFenceChar = ch;
        openFenceLen = marker.length;
        continue;
      }
      if (ch === openFenceChar && marker.length >= openFenceLen && line.trim().length === marker.length) {
        openFenceChar = null;
        openFenceLen = 0;
        continue;
      }
    }
    if (openFenceChar !== null) {
      continue;
    }

    const match = CHECKLIST_ITEM_RE.exec(line);
    if (match) {
      total += 1;
      if (match[1].toLowerCase() === "x") {
        checked += 1;
      }
    }
  }
  return { total, checked };
}

const REMARK_PLUGINS = [remarkGfm];

function transformMarkdownUrl(url: string, key: string): string {
  if (key === "href") {
    return sanitizeLinkUrl(url) ?? "";
  }
  if (key === "src") {
    return sanitizeImageUrl(url) ?? "";
  }
  return "";
}

const MARKDOWN_COMPONENTS: Components = {
  h1: ({ children }) => (
    <h1 className="m-0 border-b border-[var(--fc-border)] pb-1 text-sm font-semibold text-[var(--fc-text)]">
      {children}
    </h1>
  ),
  h2: ({ children }) => (
    <h2 className="m-0 pt-1 text-[13px] font-semibold text-[var(--fc-text)]">
      {children}
    </h2>
  ),
  h3: ({ children }) => (
    <h3 className="m-0 pt-0.5 text-xs font-semibold text-[var(--fc-text)]">
      {children}
    </h3>
  ),
  h4: ({ children }) => (
    <h4 className="m-0 pt-0.5 text-xs font-semibold text-[var(--fc-text-secondary)]">
      {children}
    </h4>
  ),
  p: ({ children }) => <p className="m-0">{children}</p>,
  ul: ({ children, className }) => {
    const isTaskList = className?.includes("contains-task-list");
    return (
      <ul
        className={
          isTaskList
            ? "m-0 list-none space-y-1.5 pl-0"
            : "m-0 list-disc space-y-1 pl-4"
        }
      >
        {children}
      </ul>
    );
  },
  ol: ({ children }) => (
    <ol className="m-0 list-decimal space-y-1 pl-4">{children}</ol>
  ),
  li: ({ children, className }) => {
    const isTaskItem = className?.includes("task-list-item");
    return (
      <li className={isTaskItem ? "flex items-start gap-2" : undefined}>
        {children}
      </li>
    );
  },
  input: ({ type, checked }) => {
    if (type !== "checkbox") return null;
    return (
      <input
        type="checkbox"
        checked={Boolean(checked)}
        readOnly
        disabled
        className="mt-0.5 h-3.5 w-3.5 shrink-0 accent-[var(--fc-emerald)]"
      />
    );
  },
  blockquote: ({ children }) => (
    <blockquote className="m-0 space-y-1 border-l-2 border-[var(--fc-accent-border)] pl-3 text-[var(--fc-text-muted)]">
      {children}
    </blockquote>
  ),
  hr: () => <hr className="my-2 border-0 border-t border-[var(--fc-border)]" />,
  pre: ({ children }) => (
    <div className="overflow-hidden rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)]">
      <pre className="fc-mono m-0 overflow-x-auto p-2.5 text-[11px] leading-relaxed text-[var(--fc-text)] [&_code]:border-0 [&_code]:bg-transparent [&_code]:p-0">
        {children}
      </pre>
    </div>
  ),
  code: ({ className, children }) => {
    const isBlock = Boolean(className?.startsWith("language-"));
    if (isBlock) {
      return <code className={`fc-mono ${className}`}>{children}</code>;
    }
    return (
      <code className="fc-mono rounded border border-[var(--fc-border)] bg-[var(--fc-surface)] px-1 py-0.5 text-[11px]">
        {children}
      </code>
    );
  },
  strong: ({ children }) => (
    <strong className="font-semibold text-[var(--fc-text)]">{children}</strong>
  ),
  em: ({ children }) => <em className="italic">{children}</em>,
  table: ({ children }) => (
    <div className="overflow-x-auto rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)]">
      <table className="w-full border-collapse text-left text-xs">
        {children}
      </table>
    </div>
  ),
  thead: ({ children }) => (
    <thead className="fc-hairline-b bg-[var(--fc-surface-recessed)] text-[11px] font-semibold text-[var(--fc-text)]">
      {children}
    </thead>
  ),
  tbody: ({ children }) => (
    <tbody className="divide-y divide-[var(--fc-border)]">{children}</tbody>
  ),
  tr: ({ children }) => <tr>{children}</tr>,
  th: ({ children }) => <th className="px-2.5 py-1.5 font-semibold">{children}</th>,
  td: ({ children }) => <td className="px-2.5 py-1.5">{children}</td>,
  a: ({ href, children }) => {
    const safeHref = sanitizeLinkUrl(href);
    if (!safeHref) {
      return <span>{children}</span>;
    }
    return (
      <a
        href={safeHref}
        target="_blank"
        rel="noopener noreferrer"
        className="text-[var(--fc-accent)] underline underline-offset-2 hover:opacity-80"
      >
        {children}
      </a>
    );
  },
  img: ({ src, alt }) => {
    // Avoid automatic remote image fetches; expose safe http(s) URLs only as explicit links.
    const safeSrc = sanitizeImageUrl(src);
    const label = (alt ?? "").trim() || "External image";
    if (!safeSrc) {
      return (
        <span className="text-[var(--fc-text-muted)]">
          [blocked image: {label}]
        </span>
      );
    }
    return (
      <a
        href={safeSrc}
        target="_blank"
        rel="noopener noreferrer"
        className="fc-mono text-[11px] text-[var(--fc-accent)] underline underline-offset-2 hover:opacity-80"
      >
        [image: {label}]
      </a>
    );
  },
};

interface MarkdownContentProps {
  markdown: string;
}

export const MarkdownContent = memo(function MarkdownContent({
  markdown,
}: MarkdownContentProps) {
  const trimmed = markdown.trim();
  const checklistStats = useMemo(
    () => (trimmed ? countChecklistItems(trimmed) : { total: 0, checked: 0 }),
    [trimmed],
  );

  if (!trimmed) {
    return (
      <div className="fc-panel-muted p-3 text-xs text-[var(--fc-text-muted)]">
        No markdown body provided.
      </div>
    );
  }

  return (
    <div className="fc-panel-muted space-y-3 p-3.5 text-xs leading-relaxed text-[var(--fc-text-secondary)]">
      {checklistStats.total > 0 && (
        <div className="flex items-center justify-between border-b border-[var(--fc-border)] pb-2">
          <span className="text-[11px] font-medium text-[var(--fc-text-muted)]">
            Acceptance Checklist
          </span>
          <span
            className={`fc-pill fc-mono ${
              checklistStats.checked >= checklistStats.total
                ? "fc-pill-emerald"
                : "fc-pill-blue"
            }`}
          >
            {checklistStats.checked}/{checklistStats.total} completed
          </span>
        </div>
      )}

      <ReactMarkdown
        remarkPlugins={REMARK_PLUGINS}
        urlTransform={transformMarkdownUrl}
        components={MARKDOWN_COMPONENTS}
        skipHtml
      >
        {trimmed}
      </ReactMarkdown>
    </div>
  );
});
