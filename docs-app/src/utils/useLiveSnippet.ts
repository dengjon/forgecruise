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

interface KeyedSnippetState {
  key: string;
  payload: LiveSnippetResult;
}

/**
 * Fetches a live repo-relative code snippet via the dev-only Vite middleware
 * `/__explorer/snippet`. Keys results by `(file, start, end, context)` so switching
 * symbols never flashes stale snippet contents under a new filename.
 */
export function useLiveSnippet(
  request: SnippetRequest | null,
  explorerMeta: ExplorerMeta | null,
): LiveSnippetResult | null {
  const [state, setState] = useState<KeyedSnippetState | null>(null);

  const file = request?.file ?? "";
  const startLine = Math.max(1, request?.startLine ?? 1);
  const endLine = Math.max(startLine, request?.endLine ?? startLine);
  const contextLines = Math.max(0, request?.contextLines ?? 2);
  const isDev = explorerMeta?.mode === "dev";
  const requestKey =
    isDev && file ? `${file}:${startLine}:${endLine}:${contextLines}` : "";

  useEffect(() => {
    if (!requestKey) {
      setState(null);
      return;
    }
    let active = true;
    const controller =
      typeof AbortController !== "undefined" ? new AbortController() : null;
    const params = new URLSearchParams({
      file,
      start: String(startLine),
      end: String(endLine),
      context: String(contextLines),
    });
    fetch(`/__explorer/snippet?${params.toString()}`, {
      signal: controller?.signal,
    })
      .then((res) => (res.ok ? res.json() : null))
      .then((payload: LiveSnippetResult | null) => {
        if (!active) return;
        if (payload && typeof payload.snippet === "string") {
          setState({ key: requestKey, payload });
        } else {
          setState((prev) => (prev?.key === requestKey ? null : prev));
        }
      })
      .catch(() => {
        if (active) {
          setState((prev) => (prev?.key === requestKey ? null : prev));
        }
      });
    return () => {
      active = false;
      controller?.abort();
    };
  }, [requestKey, file, startLine, endLine, contextLines]);

  return state && state.key === requestKey ? state.payload : null;
}
