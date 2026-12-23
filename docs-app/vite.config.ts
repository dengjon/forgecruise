import { execFile, execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import type { Plugin, ViteDevServer } from "vite";
import { defineConfig } from "vitest/config";

const DOCS_APP_DIR = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(DOCS_APP_DIR, "..");
const EXTRACTOR_SCRIPT = path.resolve(
  DOCS_APP_DIR,
  "scripts/extract_explorer_data.py",
);
const GENERATED_DATA_FILE = path.resolve(
  DOCS_APP_DIR,
  ".generated/explorer-data.json",
);
const ALLOWED_SNIPPET_EXTENSIONS = new Set([
  ".py",
  ".ts",
  ".tsx",
  ".yaml",
  ".yml",
  ".md",
  ".sh",
]);

function getLatestMtimeMs(
  dirPath: string,
  predicate: (fullPath: string) => boolean,
): number {
  if (!fs.existsSync(dirPath)) return 0;
  let latest = 0;
  const stack: string[] = [dirPath];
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
      if (entry.name.startsWith(".") || entry.name === "__pycache__") continue;
      const fullPath = path.join(current, entry.name);
      if (entry.isDirectory()) {
        stack.push(fullPath);
      } else if (entry.isFile() && predicate(fullPath)) {
        try {
          const stat = fs.statSync(fullPath);
          if (stat.mtimeMs > latest) latest = stat.mtimeMs;
        } catch {
          // ignore transient files
        }
      }
    }
  }
  return latest;
}

function isExplorerDataStale(): boolean {
  if (!fs.existsSync(GENERATED_DATA_FILE)) return true;
  let targetMtime = 0;
  try {
    targetMtime = fs.statSync(GENERATED_DATA_FILE).mtimeMs;
  } catch {
    return true;
  }

  const extractorMtime = fs.existsSync(EXTRACTOR_SCRIPT)
    ? fs.statSync(EXTRACTOR_SCRIPT).mtimeMs
    : 0;
  const docsZhMtime = getLatestMtimeMs(path.join(REPO_ROOT, "docs/zh"), () => true);
  const pyMtime = getLatestMtimeMs(path.join(REPO_ROOT, "forgecruise"), (p) =>
    p.endsWith(".py"),
  );
  const webMtime = getLatestMtimeMs(
    path.join(REPO_ROOT, "web/src"),
    (p) => p.endsWith(".ts") || p.endsWith(".tsx"),
  );

  return Math.max(extractorMtime, docsZhMtime, pyMtime, webMtime) > targetMtime;
}

function ensureExplorerDataSync(): void {
  if (!isExplorerDataStale()) return;
  fs.mkdirSync(path.dirname(GENERATED_DATA_FILE), { recursive: true });
  execFileSync(
    "python3",
    [EXTRACTOR_SCRIPT, "--out", GENERATED_DATA_FILE],
    {
      cwd: DOCS_APP_DIR,
      stdio: "inherit",
    },
  );
}

function isWatchedSourceFile(filePath: string): boolean {
  const rel = path.relative(REPO_ROOT, path.resolve(filePath)).replace(/\\/g, "/");
  if (rel.startsWith("docs/zh/")) return true;
  if (rel.startsWith("forgecruise/") && rel.endsWith(".py")) return true;
  if (rel === "docs-app/scripts/extract_explorer_data.py") return true;
  return false;
}

function readLocalSnippet(
  relPath: string,
  startLine: number,
  endLine: number,
  contextLines: number,
): {
  file: string;
  start_line: number;
  end_line: number;
  snippet_start_line: number;
  snippet_end_line: number;
  snippet: string;
  truncated: boolean;
} | null {
  const normalized = relPath.replace(/\\/g, "/").replace(/^\/+/, "");
  if (!normalized || normalized.includes("..")) return null;
  const resolved = path.resolve(REPO_ROOT, normalized);
  const repoPrefix = REPO_ROOT.endsWith(path.sep)
    ? REPO_ROOT
    : `${REPO_ROOT}${path.sep}`;
  if (!resolved.startsWith(repoPrefix)) return null;
  if (!ALLOWED_SNIPPET_EXTENSIONS.has(path.extname(resolved))) return null;
  if (!fs.existsSync(resolved) || !fs.statSync(resolved).isFile()) return null;

  const lines = fs.readFileSync(resolved, "utf-8").split(/\r?\n/);
  const total = lines.length;
  const clampedStart = Math.max(1, Math.min(total, startLine));
  const clampedEnd = Math.max(clampedStart, Math.min(total, endLine));
  const safeContext = Math.max(0, Math.min(20, contextLines));
  const snippetStart = Math.max(1, clampedStart - safeContext);
  const maxLines = 80;
  const rawEnd = Math.min(total, clampedEnd + safeContext);
  const truncated = rawEnd - snippetStart + 1 > maxLines;
  const snippetEnd = truncated ? snippetStart + maxLines - 1 : rawEnd;

  return {
    file: normalized,
    start_line: clampedStart,
    end_line: clampedEnd,
    snippet_start_line: snippetStart,
    snippet_end_line: snippetEnd,
    snippet: lines.slice(snippetStart - 1, snippetEnd).join("\n"),
    truncated,
  };
}

function forgecruiseExplorerPlugin(): Plugin {
  const isVitest = Boolean(process.env.VITEST);

  return {
    name: "forgecruise-explorer-pipeline",

    buildStart() {
      if (isVitest) return;
      ensureExplorerDataSync();
    },

    configureServer(server: ViteDevServer) {
      if (isVitest) return;
      ensureExplorerDataSync();

      const docsZhDir = path.join(REPO_ROOT, "docs/zh");
      const pyDir = path.join(REPO_ROOT, "forgecruise");
      server.watcher.add([docsZhDir, pyDir, EXTRACTOR_SCRIPT]);

      let debounceTimer: ReturnType<typeof setTimeout> | null = null;
      let running = false;
      let rerunQueued = false;

      const triggerExtract = () => {
        if (running) {
          rerunQueued = true;
          return;
        }
        running = true;
        execFile(
          "python3",
          [EXTRACTOR_SCRIPT, "--out", GENERATED_DATA_FILE],
          { cwd: DOCS_APP_DIR },
          (error, _stdout, stderr) => {
            running = false;
            if (error) {
              server.config.logger.error(
                `[forgecruise-explorer] Re-extraction failed: ${stderr || error.message}`,
              );
            } else {
              server.config.logger.info(
                "[forgecruise-explorer] Updated .generated/explorer-data.json; notifying clients.",
              );
              server.ws.send({
                type: "custom",
                event: "forgecruise:explorer-data-updated",
                data: { updatedAt: Date.now() },
              });
            }
            if (rerunQueued) {
              rerunQueued = false;
              triggerExtract();
            }
          },
        );
      };

      const scheduleExtract = (changedPath: string) => {
        if (!isWatchedSourceFile(changedPath)) return;
        if (debounceTimer) clearTimeout(debounceTimer);
        debounceTimer = setTimeout(() => {
          debounceTimer = null;
          triggerExtract();
        }, 350);
      };

      server.watcher.on("change", scheduleExtract);
      server.watcher.on("add", scheduleExtract);
      server.watcher.on("unlink", scheduleExtract);

      server.middlewares.use((req, res, next) => {
        const reqUrl = req.url ?? "";
        const parsedUrl = new URL(reqUrl, "http://127.0.0.1");

        if (parsedUrl.pathname === "/__explorer/meta") {
          res.statusCode = 200;
          res.setHeader("Content-Type", "application/json; charset=utf-8");
          res.setHeader("Cache-Control", "no-store");
          res.end(
            JSON.stringify({
              repoRoot: REPO_ROOT,
              mode: "dev",
            }),
          );
          return;
        }

        if (parsedUrl.pathname === "/__explorer/snippet") {
          const fileParam = parsedUrl.searchParams.get("file") ?? "";
          const startParam = Number.parseInt(
            parsedUrl.searchParams.get("start") ?? "1",
            10,
          );
          const endParam = Number.parseInt(
            parsedUrl.searchParams.get("end") ?? String(startParam),
            10,
          );
          const ctxParam = Number.parseInt(
            parsedUrl.searchParams.get("context") ?? "3",
            10,
          );
          const result = readLocalSnippet(
            fileParam,
            Number.isNaN(startParam) ? 1 : startParam,
            Number.isNaN(endParam) ? startParam : endParam,
            Number.isNaN(ctxParam) ? 3 : ctxParam,
          );
          if (!result) {
            res.statusCode = 404;
            res.setHeader("Content-Type", "application/json; charset=utf-8");
            res.end(JSON.stringify({ error: "Snippet unavailable" }));
            return;
          }
          res.statusCode = 200;
          res.setHeader("Content-Type", "application/json; charset=utf-8");
          res.setHeader("Cache-Control", "no-store");
          res.end(JSON.stringify(result));
          return;
        }

        if (parsedUrl.pathname === "/explorer-data.json") {
          try {
            ensureExplorerDataSync();
            const raw = fs.readFileSync(GENERATED_DATA_FILE, "utf-8");
            res.statusCode = 200;
            res.setHeader("Content-Type", "application/json; charset=utf-8");
            res.setHeader("Cache-Control", "no-store");
            res.end(raw);
          } catch (err) {
            res.statusCode = 500;
            res.setHeader("Content-Type", "application/json; charset=utf-8");
            res.end(
              JSON.stringify({
                error:
                  err instanceof Error
                    ? err.message
                    : "Failed to load explorer data",
              }),
            );
          }
          return;
        }

        next();
      });
    },

    generateBundle() {
      if (isVitest) return;
      ensureExplorerDataSync();
      const raw = fs.readFileSync(GENERATED_DATA_FILE, "utf-8");
      this.emitFile({
        type: "asset",
        fileName: "explorer-data.json",
        source: raw,
      });
    },
  };
}

export default defineConfig({
  plugins: [react(), tailwindcss(), forgecruiseExplorerPlugin()],
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes("node_modules/@shikijs/") || id.includes("node_modules/shiki/")) {
            return "vendor-shiki";
          }
          if (id.includes("node_modules/@xyflow/") || id.includes("node_modules/@dagrejs/")) {
            return "vendor-graph";
          }
          if (id.includes("node_modules/react") || id.includes("node_modules/scheduler")) {
            return "vendor-react";
          }
          return undefined;
        },
      },
    },
  },
  server: {
    port: 5175,
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/testSetup.ts"],
  },
});
