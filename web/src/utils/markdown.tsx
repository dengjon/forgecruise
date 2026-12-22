import { CheckSquare, Square } from "lucide-react";
import type { ReactNode } from "react";
import { isSafeHttpUrl } from "./format";

export interface ChecklistSummary {
  total: number;
  checked: number;
}

type MarkdownBlock =
  | { type: "heading"; level: 1 | 2 | 3 | 4; text: string }
  | { type: "code"; lang: string; content: string }
  | { type: "checklist"; items: { checked: boolean; text: string }[] }
  | { type: "ul"; items: string[] }
  | { type: "ol"; items: string[] }
  | { type: "blockquote"; lines: string[] }
  | { type: "hr" }
  | { type: "paragraph"; text: string };

const HEADING_RE = /^(#{1,4})\s+(.+?)\s*#*$/;
const FENCE_RE = /^```([a-zA-Z0-9_-]*)\s*$/;
const CHECKLIST_RE = /^\s*[-*+]\s+\[([ xX])\]\s+(.*)$/;
const BULLET_RE = /^\s*[-*+]\s+(.*)$/;
const ORDERED_RE = /^\s*\d+\.\s+(.*)$/;
const HR_RE = /^\s*(?:---+|\*\*\*+|___+)\s*$/;
const BLOCKQUOTE_RE = /^\s*>\s?(.*)$/;

function parseBlocks(markdown: string): MarkdownBlock[] {
  const lines = markdown.replace(/\r\n/g, "\n").split("\n");
  const blocks: MarkdownBlock[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    if (!line.trim()) {
      i += 1;
      continue;
    }

    const fenceMatch = FENCE_RE.exec(line.trim());
    if (fenceMatch) {
      const lang = fenceMatch[1] ?? "";
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) {
        i += 1; // consume closing fence
      }
      blocks.push({ type: "code", lang, content: codeLines.join("\n") });
      continue;
    }

    const headingMatch = HEADING_RE.exec(line.trim());
    if (headingMatch) {
      const level = Math.min(headingMatch[1].length, 4) as 1 | 2 | 3 | 4;
      blocks.push({ type: "heading", level, text: headingMatch[2] });
      i += 1;
      continue;
    }

    if (HR_RE.test(line)) {
      blocks.push({ type: "hr" });
      i += 1;
      continue;
    }

    if (BLOCKQUOTE_RE.test(line)) {
      const quoteLines: string[] = [];
      while (i < lines.length) {
        const match = BLOCKQUOTE_RE.exec(lines[i]);
        if (!match) break;
        quoteLines.push(match[1]);
        i += 1;
      }
      blocks.push({ type: "blockquote", lines: quoteLines });
      continue;
    }

    if (CHECKLIST_RE.test(line)) {
      const items: { checked: boolean; text: string }[] = [];
      while (i < lines.length) {
        const match = CHECKLIST_RE.exec(lines[i]);
        if (!match) break;
        items.push({
          checked: match[1].toLowerCase() === "x",
          text: match[2],
        });
        i += 1;
      }
      blocks.push({ type: "checklist", items });
      continue;
    }

    if (BULLET_RE.test(line)) {
      const items: string[] = [];
      while (i < lines.length) {
        if (CHECKLIST_RE.test(lines[i])) break;
        const match = BULLET_RE.exec(lines[i]);
        if (!match) break;
        items.push(match[1]);
        i += 1;
      }
      blocks.push({ type: "ul", items });
      continue;
    }

    if (ORDERED_RE.test(line)) {
      const items: string[] = [];
      while (i < lines.length) {
        const match = ORDERED_RE.exec(lines[i]);
        if (!match) break;
        items.push(match[1]);
        i += 1;
      }
      blocks.push({ type: "ol", items });
      continue;
    }

    const paragraphLines: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !FENCE_RE.test(lines[i].trim()) &&
      !HEADING_RE.test(lines[i].trim()) &&
      !HR_RE.test(lines[i]) &&
      !BLOCKQUOTE_RE.test(lines[i]) &&
      !CHECKLIST_RE.test(lines[i]) &&
      !BULLET_RE.test(lines[i]) &&
      !ORDERED_RE.test(lines[i])
    ) {
      paragraphLines.push(lines[i].trim());
      i += 1;
    }
    if (paragraphLines.length > 0) {
      blocks.push({ type: "paragraph", text: paragraphLines.join(" ") });
    }
  }

  return blocks;
}

const INLINE_TOKEN_PATTERN =
  "(`[^`]+`|\\[[^\\]]+\\]\\([^)]+\\)|\\*\\*[^*]+\\*\\*|__[^_]+__|\\*[^*\\n]+\\*|_[^_\\n]+_)";

function renderInline(text: string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  const regex = new RegExp(INLINE_TOKEN_PATTERN, "g");
  let lastIndex = 0;
  let tokenIdx = 0;

  let match: RegExpExecArray | null;
  while ((match = regex.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }
    const token = match[0];
    const key = `${keyPrefix}-${tokenIdx++}`;

    if (token.startsWith("`") && token.endsWith("`")) {
      nodes.push(
        <code
          key={key}
          className="fc-mono rounded border border-[var(--fc-border)] bg-[var(--fc-surface)] px-1 py-0.5 text-[11px]"
        >
          {token.slice(1, -1)}
        </code>,
      );
    } else if (token.startsWith("[")) {
      const splitIdx = token.indexOf("](");
      const label = token.slice(1, splitIdx);
      const href = token.slice(splitIdx + 2, -1).trim();
      if (isSafeHttpUrl(href)) {
        nodes.push(
          <a
            key={key}
            href={href}
            target="_blank"
            rel="noopener noreferrer"
            className="text-[var(--fc-accent)] underline underline-offset-2 hover:opacity-80"
          >
            {label}
          </a>,
        );
      } else {
        nodes.push(<span key={key}>{label}</span>);
      }
    } else if (
      (token.startsWith("**") && token.endsWith("**")) ||
      (token.startsWith("__") && token.endsWith("__"))
    ) {
      nodes.push(
        <strong key={key} className="font-semibold text-[var(--fc-text)]">
          {renderInline(token.slice(2, -2), `${key}-b`)}
        </strong>,
      );
    } else if (
      (token.startsWith("*") && token.endsWith("*")) ||
      (token.startsWith("_") && token.endsWith("_"))
    ) {
      nodes.push(
        <em key={key} className="italic">
          {renderInline(token.slice(1, -1), `${key}-i`)}
        </em>,
      );
    } else {
      nodes.push(token);
    }

    lastIndex = match.index + token.length;
  }

  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return nodes;
}

export function countChecklistItems(markdown: string): ChecklistSummary {
  const blocks = parseBlocks(markdown);
  let total = 0;
  let checked = 0;
  for (const block of blocks) {
    if (block.type === "checklist") {
      total += block.items.length;
      checked += block.items.filter((item) => item.checked).length;
    }
  }
  return { total, checked };
}

interface MarkdownContentProps {
  markdown: string;
}

export function MarkdownContent({ markdown }: MarkdownContentProps) {
  const trimmed = markdown.trim();
  if (!trimmed) {
    return (
      <div className="fc-panel-muted p-3 text-xs text-[var(--fc-text-muted)]">
        No markdown body provided.
      </div>
    );
  }

  const blocks = parseBlocks(trimmed);
  const checklistStats = countChecklistItems(trimmed);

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

      {blocks.map((block, index) => {
        const key = `md-block-${index}`;
        switch (block.type) {
          case "heading": {
            if (block.level === 1) {
              return (
                <h1
                  key={key}
                  className="m-0 border-b border-[var(--fc-border)] pb-1 text-sm font-semibold text-[var(--fc-text)]"
                >
                  {renderInline(block.text, key)}
                </h1>
              );
            }
            if (block.level === 2) {
              return (
                <h2
                  key={key}
                  className="m-0 pt-1 text-[13px] font-semibold text-[var(--fc-text)]"
                >
                  {renderInline(block.text, key)}
                </h2>
              );
            }
            return (
              <h3
                key={key}
                className="m-0 pt-0.5 text-xs font-semibold text-[var(--fc-text)]"
              >
                {renderInline(block.text, key)}
              </h3>
            );
          }

          case "code":
            return (
              <div
                key={key}
                className="overflow-hidden rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)]"
              >
                {block.lang ? (
                  <div className="fc-mono border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-2.5 py-1 text-[10px] uppercase text-[var(--fc-text-muted)]">
                    {block.lang}
                  </div>
                ) : null}
                <pre className="fc-mono m-0 overflow-x-auto p-2.5 text-[11px] leading-relaxed text-[var(--fc-text)]">
                  <code>{block.content}</code>
                </pre>
              </div>
            );

          case "checklist": {
            const doneCount = block.items.filter((item) => item.checked).length;
            return (
              <div key={key} className="space-y-1.5">
                <div className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                  {doneCount}/{block.items.length} checked
                </div>
                <ul className="m-0 list-none space-y-1.5 p-0">
                  {block.items.map((item, itemIdx) => (
                    <li
                      key={`${key}-chk-${itemIdx}`}
                      className="flex items-start gap-2"
                    >
                      {item.checked ? (
                        <CheckSquare className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--fc-emerald)]" />
                      ) : (
                        <Square className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--fc-text-muted)]" />
                      )}
                      <span
                        className={
                          item.checked
                            ? "text-[var(--fc-text-muted)] line-through"
                            : "text-[var(--fc-text)]"
                        }
                      >
                        {renderInline(item.text, `${key}-chk-${itemIdx}`)}
                      </span>
                    </li>
                  ))}
                </ul>
              </div>
            );
          }

          case "ul":
            return (
              <ul key={key} className="m-0 list-disc space-y-1 pl-4">
                {block.items.map((item, itemIdx) => (
                  <li key={`${key}-ul-${itemIdx}`}>
                    {renderInline(item, `${key}-ul-${itemIdx}`)}
                  </li>
                ))}
              </ul>
            );

          case "ol":
            return (
              <ol key={key} className="m-0 list-decimal space-y-1 pl-4">
                {block.items.map((item, itemIdx) => (
                  <li key={`${key}-ol-${itemIdx}`}>
                    {renderInline(item, `${key}-ol-${itemIdx}`)}
                  </li>
                ))}
              </ol>
            );

          case "blockquote":
            return (
              <blockquote
                key={key}
                className="m-0 border-l-2 border-[var(--fc-accent-border)] pl-3 text-[var(--fc-text-muted)]"
              >
                {block.lines.map((line, lineIdx) => (
                  <p key={`${key}-bq-${lineIdx}`} className="m-0">
                    {renderInline(line, `${key}-bq-${lineIdx}`)}
                  </p>
                ))}
              </blockquote>
            );

          case "hr":
            return (
              <hr
                key={key}
                className="my-2 border-0 border-t border-[var(--fc-border)]"
              />
            );

          case "paragraph":
            return (
              <p key={key} className="m-0">
                {renderInline(block.text, key)}
              </p>
            );
        }
      })}
    </div>
  );
}
