import { Check, Copy, ExternalLink, FileCode2 } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import type { ThemedToken } from "shiki/core";
import type {
  ExplorerMeta,
  SupportedHighlightLanguage,
  ThemeMode,
} from "../types/explorer";
import { tokenizeSource, tokenizeSourceSync } from "../utils/highlighter";

export interface CodeSpotlightProps {
  file: string;
  symbol: string;
  label?: string | null;
  language: SupportedHighlightLanguage | string;
  code: string;
  snippetStartLine: number;
  highlightStartLine: number;
  highlightEndLine: number;
  truncated?: boolean;
  theme: ThemeMode;
  explorerMeta?: ExplorerMeta | null;
  compact?: boolean;
}

function buildIdeHref(
  repoRoot: string,
  file: string,
  line: number,
): string | null {
  const cleanRoot = repoRoot.trim().replace(/\/+$/, "");
  const cleanFile = file.trim().replace(/^\/+/, "");
  if (!cleanRoot || !cleanFile) return null;
  const fullPath = `${cleanRoot}/${cleanFile}`;
  const encodedPath = fullPath
    .split("/")
    .map((segment) => encodeURIComponent(segment))
    .join("/");
  return `vscode://file${encodedPath.startsWith("/") ? "" : "/"}${encodedPath}:${Math.max(1, line)}`;
}

export function CodeSpotlight({
  file,
  symbol,
  label,
  language,
  code,
  snippetStartLine,
  highlightStartLine,
  highlightEndLine,
  truncated = false,
  theme,
  explorerMeta = null,
  compact = false,
}: CodeSpotlightProps) {
  const syncTokens = useMemo(
    () => tokenizeSourceSync(code, language, theme),
    [code, language, theme],
  );
  const [asyncTokens, setAsyncTokens] = useState<ThemedToken[][] | null>(null);
  const [copied, setCopied] = useState(false);

  const rawLines = useMemo(() => code.split("\n"), [code]);

  useEffect(() => {
    if (syncTokens !== null) {
      return;
    }
    let active = true;
    tokenizeSource(code, language, theme)
      .then((result) => {
        if (active) setAsyncTokens(result);
      })
      .catch(() => {
        if (active) setAsyncTokens(null);
      });
    return () => {
      active = false;
    };
  }, [code, language, theme, syncTokens]);

  const tokens = syncTokens ?? asyncTokens;

  const pathWithLine = `${file}:${highlightStartLine}`;
  const ideHref =
    explorerMeta?.mode === "dev" && explorerMeta.repoRoot
      ? buildIdeHref(explorerMeta.repoRoot, file, highlightStartLine)
      : null;

  const handleCopy = async () => {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(pathWithLine);
      }
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      setCopied(false);
    }
  };

  return (
    <div
      className="overflow-hidden rounded-lg border border-[var(--fc-border)] bg-[var(--fc-code-bg)]"
      data-testid="code-spotlight"
    >
      {/* Header bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-2">
        <div className="flex min-w-0 items-center gap-2">
          <FileCode2 className="h-3.5 w-3.5 shrink-0 text-[var(--fc-accent)]" />
          <span
            className="fc-mono truncate text-[11.5px] font-medium text-[var(--fc-text)]"
            title={file}
          >
            {file}
          </span>
          <span className="fc-pill fc-pill-accent fc-mono text-[10.5px]">
            L{highlightStartLine}
            {highlightEndLine > highlightStartLine
              ? `-L${highlightEndLine}`
              : ""}
          </span>
        </div>

        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={handleCopy}
            className="fc-btn px-2 py-1 text-[11px]"
            title={`复制 ${pathWithLine}`}
          >
            {copied ? (
              <>
                <Check className="h-3 w-3 text-[var(--fc-emerald)]" />
                <span>已复制</span>
              </>
            ) : (
              <>
                <Copy className="h-3 w-3 text-[var(--fc-text-muted)]" />
                <span>Copy path:line</span>
              </>
            )}
          </button>

          {ideHref ? (
            <a
              href={ideHref}
              className="fc-btn px-2 py-1 text-[11px] no-underline"
              title="在本地 IDE 中打开对应源码行"
            >
              <ExternalLink className="h-3 w-3 text-[var(--fc-accent)]" />
              <span>Open in IDE</span>
            </a>
          ) : null}
        </div>
      </div>

      {/* Symbol sub-bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--fc-border)]/70 bg-[var(--fc-surface)] px-3 py-1.5 text-[11px]">
        <div className="flex min-w-0 items-center gap-2">
          <span className="text-[var(--fc-text-muted)]">符号</span>
          <code className="fc-mono truncate font-semibold text-[var(--fc-text)]">
            {symbol}
          </code>
          {label ? (
            <span className="truncate text-[var(--fc-text-secondary)]">
              · {label}
            </span>
          ) : null}
        </div>
        <span className="fc-mono text-[10px] uppercase tracking-wider text-[var(--fc-text-muted)]">
          {language}
        </span>
      </div>

      {/* Code viewport */}
      <div
        className={`overflow-x-auto ${compact ? "max-h-[340px]" : "max-h-[540px]"} overflow-y-auto`}
      >
        <div className="fc-mono min-w-max py-2 text-[11.5px] leading-[1.6]">
          {rawLines.map((rawLine, idx) => {
            const lineNumber = snippetStartLine + idx;
            const isTargetLine =
              lineNumber >= highlightStartLine &&
              lineNumber <= highlightEndLine;
            const isDimmedContext =
              !isTargetLine &&
              highlightStartLine >= snippetStartLine &&
              highlightEndLine >= highlightStartLine;
            const lineTokens = tokens?.[idx];

            return (
              <div
                key={`line-${lineNumber}`}
                data-line={lineNumber}
                data-highlighted={isTargetLine ? "true" : "false"}
                className="flex items-stretch transition-opacity"
                style={{
                  backgroundColor: isTargetLine
                    ? "var(--fc-code-highlight)"
                    : "transparent",
                  borderLeft: isTargetLine
                    ? "2.5px solid var(--fc-code-highlight-bar)"
                    : "2.5px solid transparent",
                  opacity: isDimmedContext ? 0.56 : 1,
                }}
              >
                <span
                  aria-hidden="true"
                  className="select-none px-3 text-right text-[11px]"
                  style={{
                    minWidth: "3.4rem",
                    color: isTargetLine
                      ? "var(--fc-accent)"
                      : "var(--fc-code-gutter)",
                    fontWeight: isTargetLine ? 600 : 400,
                  }}
                >
                  {lineNumber}
                </span>
                <span className="whitespace-pre pr-4">
                  {lineTokens && lineTokens.length > 0
                    ? lineTokens.map((tok, tokIdx) => (
                        <span
                          key={`tok-${lineNumber}-${tokIdx}`}
                          style={{
                            color: tok.color,
                            fontStyle:
                              tok.fontStyle && (tok.fontStyle & 1) !== 0
                                ? "italic"
                                : undefined,
                            fontWeight:
                              tok.fontStyle && (tok.fontStyle & 2) !== 0
                                ? 600
                                : undefined,
                          }}
                        >
                          {tok.content}
                        </span>
                      ))
                    : rawLine || " "}
                </span>
              </div>
            );
          })}
        </div>
      </div>

      {truncated ? (
        <div className="border-t border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-1.5 text-[11px] text-[var(--fc-text-muted)]">
          已按 80 行上限截断展示（完整定义跨行 L{highlightStartLine}-L
          {highlightEndLine}）
        </div>
      ) : null}
    </div>
  );
}
