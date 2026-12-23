import { useEffect, useState } from "react";
import type { ExplorerMeta } from "../types/explorer";

export interface LiveSnippetResult {
  file: string;
  start_line: number;
  end_line: number;
  snippet_start_line: number;
  snippet_end_line: number;
  snippet: string;
  truncated: boolean;
}

export interface SnippetRequest {
  file: string;
  startLine: number;
  endLine: number;
  contextLines?: number;
}

/**
 * Fetches a live repo-relative code snippet via the dev-only Vite middleware
 * `/__explorer/snippet`. In static builds or offline mode, returns `null` cleanly
 * so callers fall back to embedded extracted signatures/definitions.
 */
export function useLiveSnippet(
  request: SnippetRequest | null,
  explorerMeta: ExplorerMeta | null,
): LiveSnippetResult | null {
  const [result, setResult] = useState<LiveSnippetResult | null>(null);

  const file = request?.file ?? "";
  const startLine = request?.startLine ?? 1;
  const endLine = request?.endLine ?? 1;
  const contextLines = request?.contextLines ?? 2;
  const isDev = explorerMeta?.mode === "dev";

  useEffect(() => {
    if (!isDev || !file) {
      setResult(null);
      return;
    }
    let active = true;
    const params = new URLSearchParams({
      file,
      start: String(Math.max(1, startLine)),
      end: String(Math.max(startLine, endLine)),
      context: String(Math.max(0, contextLines)),
    });
    fetch(`/__explorer/snippet?${params.toString()}`)
      .then((res) => (res.ok ? res.json() : null))
      .then((payload: LiveSnippetResult | null) => {
        if (active) setResult(payload);
      })
      .catch(() => {
        if (active) setResult(null);
      });
    return () => {
      active = false;
    };
  }, [isDev, file, startLine, endLine, contextLines]);

  return result;
}
