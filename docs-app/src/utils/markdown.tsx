/**
 * Pure-React XSS-safe Markdown renderer (pure React elements, zero raw HTML injection).
 * Supports headings, paragraphs, bold/emphasis, inline code, safe links,
 * fenced code blocks, unordered/ordered lists, checklists, blockquotes,
 * horizontal rules, and GitHub-flavored Markdown tables.
 */

import { CheckSquare, Square } from "lucide-react";
import type { ReactNode } from "react";

type MarkdownBlock =
  | { type: "heading"; level: 1 | 2 | 3 | 4; text: string }
  | { type: "code"; lang: string; content: string }
  | { type: "checklist"; items: { checked: boolean; text: string }[] }
  | { type: "ul"; items: string[] }
  | { type: "ol"; items: string[] }
  | { type: "blockquote"; lines: string[] }
  | { type: "table"; headers: string[]; alignments: Array<"left" | "center" | "right">; rows: string[][] }
  | { type: "hr" }
  | { type: "paragraph"; text: string };

const HEADING_RE = /^(#{1,4})\s+(.+?)\s*#*$/;
const FENCE_RE = /^```([a-zA-Z0-9_-]*)\s*$/;
const CHECKLIST_RE = /^\s*[-*+]\s+\[([ xX])\]\s+(.*)$/;
const BULLET_RE = /^\s*[-*+]\s+(.*)$/;
const ORDERED_RE = /^\s*\d+\.\s+(.*)$/;
const HR_RE = /^\s*(?:---+|\*\*\*+|___+)\s*$/;
const BLOCKQUOTE_RE = /^\s*>\s?(.*)$/;
const TABLE_SEP_CELL_RE = /^:?-{3,}:?$/;

export function isSafeLinkUrl(rawUrl: string): boolean {
  const trimmed = rawUrl.trim();
  if (!trimmed) return false;
  const lower = trimmed.toLowerCase();
  if (lower.startsWith("http://") || lower.startsWith("https://")) {
    return true;
  }
  return false;
}

function splitTableRow(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  const cells: string[] = [];
  let current = "";
  for (let idx = 0; idx < trimmed.length; idx += 1) {
    const ch = trimmed[idx];
    if (ch === "\\" && idx + 1 < trimmed.length && trimmed[idx + 1] === "|") {
      current += "|";
      idx += 1;
    } else if (ch === "|") {
      cells.push(current.trim());
      current = "";
    } else {
      current += ch;
    }
  }
  cells.push(current.trim());
  return cells;
}

function parseTableSeparator(
  line: string,
): Array<"left" | "center" | "right"> | null {
  if (!line.includes("|")) return null;
  const cells = splitTableRow(line);
  if (cells.length === 0) return null;
  const alignments: Array<"left" | "center" | "right"> = [];
  for (const cell of cells) {
    const compact = cell.replace(/\s+/g, "");
    if (!TABLE_SEP_CELL_RE.test(compact)) return null;
    if (compact.startsWith(":") && compact.endsWith(":")) {
      alignments.push("center");
    } else if (compact.endsWith(":")) {
      alignments.push("right");
    } else {
      alignments.push("left");
    }
  }
  return alignments;
}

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
      if (i < lines.length) i += 1;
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

    // GFM Table detection: header row + separator row
    if (
      line.includes("|") &&
      i + 1 < lines.length &&
      parseTableSeparator(lines[i + 1]) !== null
    ) {
      const headers = splitTableRow(line);
      const alignments = parseTableSeparator(lines[i + 1]) ?? [];
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        rows.push(splitTableRow(lines[i]));
        i += 1;
      }
      blocks.push({ type: "table", headers, alignments, rows });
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
      !ORDERED_RE.test(lines[i]) &&
      !(
        lines[i].includes("|") &&
        i + 1 < lines.length &&
        parseTableSeparator(lines[i + 1]) !== null
      )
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

export function renderInlineMarkdown(text: string, keyPrefix: string): ReactNode[] {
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
          className="fc-mono rounded border border-[var(--fc-border)] bg-[var(--fc-surface-muted)] px-1.5 py-0.5 text-[11.5px] text-[var(--fc-text)]"
        >
          {token.slice(1, -1)}
        </code>,
      );
    } else if (token.startsWith("[")) {
      const splitIdx = token.indexOf("](");
      const label = token.slice(1, splitIdx);
      const href = token.slice(splitIdx + 2, -1).trim();
      if (isSafeLinkUrl(href)) {
        nodes.push(
          <a
            key={key}
            href={href}
            target="_blank"
            rel="noopener noreferrer"
            className="text-[var(--fc-accent)] underline underline-offset-2 hover:opacity-80"
          >
            {renderInlineMarkdown(label, `${key}-lnk`)}
          </a>,
        );
      } else {
        nodes.push(
          <span key={key} className="font-medium text-[var(--fc-text)]">
            {renderInlineMarkdown(label, `${key}-txt`)}
          </span>,
        );
      }
    } else if (
      (token.startsWith("**") && token.endsWith("**")) ||
      (token.startsWith("__") && token.endsWith("__"))
    ) {
      nodes.push(
        <strong key={key} className="font-semibold text-[var(--fc-text)]">
          {renderInlineMarkdown(token.slice(2, -2), `${key}-b`)}
        </strong>,
      );
    } else if (
      (token.startsWith("*") && token.endsWith("*")) ||
      (token.startsWith("_") && token.endsWith("_"))
    ) {
      nodes.push(
        <em key={key} className="italic">
          {renderInlineMarkdown(token.slice(1, -1), `${key}-i`)}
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

interface SafeMarkdownProps {
  markdown: string;
  compact?: boolean;
  className?: string;
}

export function SafeMarkdown({
  markdown,
  compact = false,
  className = "",
}: SafeMarkdownProps) {
  const trimmed = markdown.trim();
  if (!trimmed) return null;

  const blocks = parseBlocks(trimmed);

  return (
    <div
      className={`${compact ? "space-y-2 text-[12.5px]" : "space-y-3.5 text-[13px]"} leading-relaxed text-[var(--fc-text-secondary)] ${className}`}
    >
      {blocks.map((block, index) => {
        const key = `md-${index}`;
        switch (block.type) {
          case "heading": {
            if (block.level === 1) {
              return (
                <h1
                  key={key}
                  className="m-0 border-b border-[var(--fc-border)] pb-2 text-lg font-semibold tracking-tight text-[var(--fc-text)]"
                >
                  {renderInlineMarkdown(block.text, key)}
                </h1>
              );
            }
            if (block.level === 2) {
              return (
                <h2
                  key={key}
                  className="m-0 pt-2 text-[15px] font-semibold tracking-tight text-[var(--fc-text)]"
                >
                  {renderInlineMarkdown(block.text, key)}
                </h2>
              );
            }
            if (block.level === 3) {
              return (
                <h3
                  key={key}
                  className="m-0 pt-1 text-[13.5px] font-semibold text-[var(--fc-text)]"
                >
                  {renderInlineMarkdown(block.text, key)}
                </h3>
              );
            }
            return (
              <h4
                key={key}
                className="m-0 text-[12.5px] font-semibold text-[var(--fc-text)]"
              >
                {renderInlineMarkdown(block.text, key)}
              </h4>
            );
          }

          case "code":
            return (
              <div
                key={key}
                className="overflow-hidden rounded-lg border border-[var(--fc-border)] bg-[var(--fc-code-bg)]"
              >
                {block.lang ? (
                  <div className="fc-mono border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-1 text-[10px] uppercase tracking-wider text-[var(--fc-text-muted)]">
                    {block.lang}
                  </div>
                ) : null}
                <pre className="fc-mono m-0 overflow-x-auto p-3 text-[11.5px] leading-relaxed text-[var(--fc-text)]">
                  <code>{block.content}</code>
                </pre>
              </div>
            );

          case "table":
            return (
              <div
                key={key}
                className="overflow-x-auto rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface)]"
              >
                <table className="w-full border-collapse text-left text-[12px]">
                  <thead>
                    <tr className="border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)]">
                      {block.headers.map((header, hIdx) => (
                        <th
                          key={`${key}-th-${hIdx}`}
                          style={{
                            textAlign: block.alignments[hIdx] ?? "left",
                          }}
                          className="px-3 py-2 font-semibold text-[var(--fc-text)]"
                        >
                          {renderInlineMarkdown(header, `${key}-th-${hIdx}`)}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {block.rows.map((row, rIdx) => (
                      <tr
                        key={`${key}-tr-${rIdx}`}
                        className="border-b border-[var(--fc-border)] last:border-b-0"
                      >
                        {block.headers.map((_, cIdx) => (
                          <td
                            key={`${key}-td-${rIdx}-${cIdx}`}
                            style={{
                              textAlign: block.alignments[cIdx] ?? "left",
                            }}
                            className="px-3 py-2 align-top text-[var(--fc-text-secondary)]"
                          >
                            {renderInlineMarkdown(
                              row[cIdx] ?? "",
                              `${key}-td-${rIdx}-${cIdx}`,
                            )}
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            );

          case "checklist":
            return (
              <ul key={key} className="m-0 list-none space-y-1.5 p-0">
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
                      {renderInlineMarkdown(item.text, `${key}-chk-${itemIdx}`)}
                    </span>
                  </li>
                ))}
              </ul>
            );

          case "ul":
            return (
              <ul key={key} className="m-0 list-disc space-y-1.5 pl-5">
                {block.items.map((item, itemIdx) => (
                  <li key={`${key}-ul-${itemIdx}`}>
                    {renderInlineMarkdown(item, `${key}-ul-${itemIdx}`)}
                  </li>
                ))}
              </ul>
            );

          case "ol":
            return (
              <ol key={key} className="m-0 list-decimal space-y-1.5 pl-5">
                {block.items.map((item, itemIdx) => (
                  <li key={`${key}-ol-${itemIdx}`}>
                    {renderInlineMarkdown(item, `${key}-ol-${itemIdx}`)}
                  </li>
                ))}
              </ol>
            );

          case "blockquote":
            return (
              <blockquote
                key={key}
                className="m-0 rounded-r-md border-l-2 border-[var(--fc-accent)] bg-[var(--fc-accent-bg)]/40 px-3 py-2 text-[var(--fc-text-secondary)]"
              >
                {block.lines.map((line, lineIdx) => (
                  <p key={`${key}-bq-${lineIdx}`} className="m-0">
                    {renderInlineMarkdown(line, `${key}-bq-${lineIdx}`)}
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
                {renderInlineMarkdown(block.text, key)}
              </p>
            );
        }
      })}
    </div>
  );
}
