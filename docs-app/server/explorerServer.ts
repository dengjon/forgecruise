import crypto from "node:crypto";
import fs from "node:fs";
import type { IncomingMessage, ServerResponse } from "node:http";
import path from "node:path";

export const ALLOWED_SNIPPET_EXTENSIONS = new Set([
  ".py",
  ".ts",
  ".tsx",
  ".yaml",
  ".yml",
  ".md",
]);

export const ALLOWED_SNIPPET_PREFIXES = [
  "forgecruise/",
  "web/src/",
  "tests/",
  "docs/zh/",
  "docs-app/scripts/",
  "docs-app/src/",
] as const;

export const MAX_SNIPPET_FILE_BYTES = 512 * 1024;
export const MAX_SNIPPET_RESPONSE_BYTES = 32 * 1024;
export const MAX_SNIPPET_LINES = 80;
export const MAX_SNIPPET_CONTEXT = 20;

export interface SnippetResponsePayload {
  file: string;
  start_line: number;
  end_line: number;
  snippet_start_line: number;
  snippet_end_line: number;
  snippet: string;
  truncated: boolean;
}

export type SnippetReadResult =
  | { ok: true; payload: SnippetResponsePayload }
  | { ok: false; status: number; error: string };

const LOOPBACK_HOSTNAMES = new Set(["localhost", "127.0.0.1", "::1", "[::1]"]);

export function isLoopbackHostname(rawHost: string | undefined): boolean {
  if (!rawHost) return false;
  const trimmed = rawHost.trim().toLowerCase();
  if (!trimmed || trimmed.includes("/") || trimmed.includes("@")) return false;
  if (trimmed.startsWith("[")) {
    const closeIdx = trimmed.indexOf("]");
    if (closeIdx < 0) return false;
    const hostPart = trimmed.slice(0, closeIdx + 1);
    const rest = trimmed.slice(closeIdx + 1);
    if (rest && !/^:\d{1,5}$/.test(rest)) return false;
    return LOOPBACK_HOSTNAMES.has(hostPart);
  }
  const colonIdx = trimmed.indexOf(":");
  const hostPart = colonIdx >= 0 ? trimmed.slice(0, colonIdx) : trimmed;
  const portPart = colonIdx >= 0 ? trimmed.slice(colonIdx + 1) : "";
  if (portPart && !/^\d{1,5}$/.test(portPart)) return false;
  return LOOPBACK_HOSTNAMES.has(hostPart);
}

export function isAllowedLoopbackOrigin(
  rawOrigin: string | undefined,
): boolean {
  if (!rawOrigin) return true;
  try {
    const parsed = new URL(rawOrigin);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return false;
    }
    return isLoopbackHostname(parsed.hostname);
  } catch {
    return false;
  }
}

export function validateLoopbackRequest(
  req: Pick<IncomingMessage, "method" | "headers">,
): { ok: true } | { ok: false; status: number; error: string } {
  const method = (req.method ?? "GET").toUpperCase();
  if (method !== "GET" && method !== "HEAD") {
    return { ok: false, status: 405, error: "Method not allowed" };
  }
  const hostHeader = Array.isArray(req.headers.host)
    ? req.headers.host[0]
    : req.headers.host;
  if (!isLoopbackHostname(hostHeader)) {
    return { ok: false, status: 403, error: "Forbidden host" };
  }
  const originHeader = Array.isArray(req.headers.origin)
    ? req.headers.origin[0]
    : req.headers.origin;
  if (!isAllowedLoopbackOrigin(originHeader)) {
    return { ok: false, status: 403, error: "Forbidden origin" };
  }
  return { ok: true };
}

export function parseStrictIntParam(
  raw: string | null,
  fallback: number,
  min: number,
  max: number,
): number | null {
  if (raw === null || raw.trim() === "") return fallback;
  if (!/^-?\d+$/.test(raw.trim())) return null;
  const parsed = Number.parseInt(raw.trim(), 10);
  if (!Number.isSafeInteger(parsed) || parsed < min || parsed > max) {
    return null;
  }
  return parsed;
}

function isAllowedRepoRelPath(relPosix: string): boolean {
  if (!relPosix || relPosix.includes("\0")) return false;
  const segments = relPosix.split("/");
  if (
    segments.some(
      (seg) => !seg || seg === "." || seg === ".." || seg.startsWith("."),
    )
  ) {
    return false;
  }
  if (!ALLOWED_SNIPPET_PREFIXES.some((prefix) => relPosix.startsWith(prefix))) {
    return false;
  }
  return ALLOWED_SNIPPET_EXTENSIONS.has(path.extname(relPosix).toLowerCase());
}

export function readSafeLocalSnippet(
  repoRoot: string,
  relPath: string,
  startLine: number,
  endLine: number,
  contextLines: number,
): SnippetReadResult {
  if (
    !Number.isSafeInteger(startLine) ||
    !Number.isSafeInteger(endLine) ||
    !Number.isSafeInteger(contextLines) ||
    startLine < 1 ||
    endLine < 1 ||
    contextLines < 0
  ) {
    return { ok: false, status: 400, error: "Invalid line range" };
  }

  const normalized = relPath.trim().replace(/\\/g, "/").replace(/^\/+/, "");
  if (!isAllowedRepoRelPath(normalized)) {
    return { ok: false, status: 404, error: "Snippet unavailable" };
  }

  let repoReal: string;
  let targetReal: string;
  try {
    repoReal = fs.realpathSync(repoRoot);
    const candidate = path.resolve(repoReal, normalized);
    const repoPrefix = repoReal.endsWith(path.sep)
      ? repoReal
      : `${repoReal}${path.sep}`;
    if (!candidate.startsWith(repoPrefix)) {
      return { ok: false, status: 404, error: "Snippet unavailable" };
    }
    targetReal = fs.realpathSync(candidate);
    if (!targetReal.startsWith(repoPrefix)) {
      return { ok: false, status: 404, error: "Snippet unavailable" };
    }
  } catch {
    return { ok: false, status: 404, error: "Snippet unavailable" };
  }

  const realRelPosix = path.relative(repoReal, targetReal).replace(/\\/g, "/");
  if (!isAllowedRepoRelPath(realRelPosix)) {
    return { ok: false, status: 404, error: "Snippet unavailable" };
  }

  let fd: number | null = null;
  try {
    fd = fs.openSync(targetReal, fs.constants.O_RDONLY);
    const stat = fs.fstatSync(fd);
    if (!stat.isFile()) {
      return { ok: false, status: 404, error: "Snippet unavailable" };
    }
    if (stat.size > MAX_SNIPPET_FILE_BYTES) {
      return { ok: false, status: 413, error: "File exceeds snippet size limit" };
    }
    const buffer = Buffer.allocUnsafe(stat.size);
    let offset = 0;
    while (offset < stat.size) {
      const bytesRead = fs.readSync(fd, buffer, offset, stat.size - offset, offset);
      if (bytesRead <= 0) break;
      offset += bytesRead;
    }
    const content = buffer.subarray(0, offset).toString("utf-8");
    const lines = content.split(/\r?\n/);
    const total = Math.max(1, lines.length);
    const clampedStart = Math.max(1, Math.min(total, startLine));
    const clampedEnd = Math.max(clampedStart, Math.min(total, endLine));
    const safeContext = Math.max(0, Math.min(MAX_SNIPPET_CONTEXT, contextLines));
    const snippetStart = Math.max(1, clampedStart - safeContext);
    const rawEnd = Math.min(total, clampedEnd + safeContext);

    let truncated = rawEnd - snippetStart + 1 > MAX_SNIPPET_LINES;
    let snippetEnd = truncated ? snippetStart + MAX_SNIPPET_LINES - 1 : rawEnd;
    const selectedLines: string[] = [];
    let byteCount = 0;
    for (let lineNum = snippetStart; lineNum <= snippetEnd; lineNum += 1) {
      const lineText = lines[lineNum - 1] ?? "";
      const nextBytes =
        Buffer.byteLength(lineText, "utf-8") + (selectedLines.length > 0 ? 1 : 0);
      if (
        selectedLines.length > 0 &&
        byteCount + nextBytes > MAX_SNIPPET_RESPONSE_BYTES
      ) {
        truncated = true;
        snippetEnd = lineNum - 1;
        break;
      }
      if (
        selectedLines.length === 0 &&
        nextBytes > MAX_SNIPPET_RESPONSE_BYTES
      ) {
        const sliced = Buffer.from(lineText, "utf-8")
          .subarray(0, MAX_SNIPPET_RESPONSE_BYTES)
          .toString("utf-8");
        selectedLines.push(sliced);
        truncated = true;
        snippetEnd = lineNum;
        break;
      }
      selectedLines.push(lineText);
      byteCount += nextBytes;
    }

    return {
      ok: true,
      payload: {
        file: realRelPosix,
        start_line: clampedStart,
        end_line: clampedEnd,
        snippet_start_line: snippetStart,
        snippet_end_line: snippetEnd,
        snippet: selectedLines.join("\n"),
        truncated,
      },
    };
  } catch {
    return { ok: false, status: 500, error: "Failed to read snippet" };
  } finally {
    if (fd !== null) {
      try {
        fs.closeSync(fd);
      } catch {
        // ignore close error
      }
    }
  }
}

export function isWatchedExplorerInput(repoRoot: string, filePath: string): boolean {
  const rel = path
    .relative(path.resolve(repoRoot), path.resolve(filePath))
    .replace(/\\/g, "/");
  if (!rel || rel.startsWith("../")) return false;
  if (rel === "docs-app/scripts/extract_explorer_data.py") return true;
  if (rel.startsWith("docs/zh/")) return true;
  if (rel.startsWith("forgecruise/") && rel.endsWith(".py")) return true;
  if (rel.startsWith("tests/") && rel.endsWith(".py")) return true;
  if (
    rel.startsWith("web/src/") &&
    (rel.endsWith(".ts") || rel.endsWith(".tsx"))
  ) {
    return true;
  }
  return false;
}

function collectInputFingerprints(
  repoRoot: string,
  dirRel: string,
  predicate: (relPosix: string) => boolean,
  out: string[],
): void {
  const rootAbs = path.join(repoRoot, dirRel);
  if (!fs.existsSync(rootAbs)) return;
  const stack: string[] = [rootAbs];
  while (stack.length > 0) {
    const current = stack.pop();
    if (!current) continue;
    let entries: fs.Dirent[];
    try {
      entries = fs.readdirSync(current, { withFileTypes: true });
    } catch {
      continue;
    }
    for (const entry of entries) {
      if (
        entry.name.startsWith(".") ||
        entry.name === "__pycache__" ||
        entry.name === "node_modules"
      ) {
        continue;
      }
      const fullPath = path.join(current, entry.name);
      if (entry.isDirectory()) {
        stack.push(fullPath);
      } else if (entry.isFile()) {
        const relPosix = path.relative(repoRoot, fullPath).replace(/\\/g, "/");
        if (!predicate(relPosix)) continue;
        try {
          const stat = fs.statSync(fullPath);
          out.push(`${relPosix}:${stat.size}:${Math.trunc(stat.mtimeMs)}`);
        } catch {
          // ignore transient files
        }
      }
    }
  }
}

export function computeExplorerInputsDigest(repoRoot: string): string {
  const records: string[] = [];
  const extractorPath = path.join(
    repoRoot,
    "docs-app/scripts/extract_explorer_data.py",
  );
  if (fs.existsSync(extractorPath)) {
    try {
      const stat = fs.statSync(extractorPath);
      records.push(
        `docs-app/scripts/extract_explorer_data.py:${stat.size}:${Math.trunc(stat.mtimeMs)}`,
      );
    } catch {
      // ignore
    }
  }
  collectInputFingerprints(repoRoot, "docs/zh", () => true, records);
  collectInputFingerprints(
    repoRoot,
    "forgecruise",
    (rel) => rel.endsWith(".py"),
    records,
  );
  collectInputFingerprints(
    repoRoot,
    "tests",
    (rel) => rel.endsWith(".py"),
    records,
  );
  collectInputFingerprints(
    repoRoot,
    "web/src",
    (rel) => rel.endsWith(".ts") || rel.endsWith(".tsx"),
    records,
  );
  records.sort();
  return crypto.createHash("sha256").update(records.join("\n")).digest("hex");
}

export interface ExplorerMiddlewareOptions {
  repoRoot: string;
  generatedDataFile: string;
  ensureExplorerDataSync: () => void;
}

function sendJson(
  res: ServerResponse,
  statusCode: number,
  body: unknown,
): void {
  res.statusCode = statusCode;
  res.setHeader("Content-Type", "application/json; charset=utf-8");
  res.setHeader("Cache-Control", "no-store");
  res.end(JSON.stringify(body));
}

export function createExplorerMiddleware(options: ExplorerMiddlewareOptions) {
  return (
    req: IncomingMessage,
    res: ServerResponse,
    next: (err?: unknown) => void,
  ): void => {
    const reqUrl = req.url ?? "";
    let parsedUrl: URL;
    try {
      parsedUrl = new URL(reqUrl, "http://127.0.0.1");
    } catch {
      next();
      return;
    }

    const isExplorerRoute =
      parsedUrl.pathname === "/__explorer/meta" ||
      parsedUrl.pathname === "/__explorer/snippet" ||
      parsedUrl.pathname === "/explorer-data.json";
    if (!isExplorerRoute) {
      next();
      return;
    }

    const auth = validateLoopbackRequest(req);
    if (!auth.ok) {
      sendJson(res, auth.status, { error: auth.error });
      return;
    }

    if (parsedUrl.pathname === "/__explorer/meta") {
      sendJson(res, 200, {
        repoRoot: options.repoRoot,
        mode: "dev",
      });
      return;
    }

    if (parsedUrl.pathname === "/__explorer/snippet") {
      const fileParam = parsedUrl.searchParams.get("file") ?? "";
      const startParam = parseStrictIntParam(
        parsedUrl.searchParams.get("start"),
        1,
        1,
        1_000_000,
      );
      if (startParam === null) {
        sendJson(res, 400, { error: "Invalid start line" });
        return;
      }
      const endParam = parseStrictIntParam(
        parsedUrl.searchParams.get("end"),
        startParam,
        1,
        1_000_000,
      );
      if (endParam === null) {
        sendJson(res, 400, { error: "Invalid end line" });
        return;
      }
      const ctxParam = parseStrictIntParam(
        parsedUrl.searchParams.get("context"),
        3,
        0,
        MAX_SNIPPET_CONTEXT,
      );
      if (ctxParam === null) {
        sendJson(res, 400, { error: "Invalid context lines" });
        return;
      }
      const result = readSafeLocalSnippet(
        options.repoRoot,
        fileParam,
        startParam,
        endParam,
        ctxParam,
      );
      if (!result.ok) {
        sendJson(res, result.status, { error: result.error });
        return;
      }
      sendJson(res, 200, result.payload);
      return;
    }

    if (parsedUrl.pathname === "/explorer-data.json") {
      try {
        options.ensureExplorerDataSync();
        const raw = fs.readFileSync(options.generatedDataFile, "utf-8");
        res.statusCode = 200;
        res.setHeader("Content-Type", "application/json; charset=utf-8");
        res.setHeader("Cache-Control", "no-store");
        res.end(raw);
      } catch {
        sendJson(res, 500, { error: "Failed to load explorer data" });
      }
    }
  };
}
