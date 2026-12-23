import { execFile, execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import type { Plugin, ViteDevServer } from "vite";
import { defineConfig } from "vitest/config";
import {
  computeExplorerInputsDigest,
  createExplorerMiddleware,
  isWatchedExplorerInput,
} from "./server/explorerServer";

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
const GENERATED_DIGEST_FILE = path.resolve(
  DOCS_APP_DIR,
  ".generated/explorer-data.digest",
);

function isExplorerDataStale(currentDigest: string): boolean {
  if (!fs.existsSync(GENERATED_DATA_FILE) || !fs.existsSync(GENERATED_DIGEST_FILE)) {
    return true;
  }
  try {
    const savedDigest = fs.readFileSync(GENERATED_DIGEST_FILE, "utf-8").trim();
    return savedDigest !== currentDigest;
  } catch {
    return true;
  }
}

function writeInputsDigest(digest: string): void {
  fs.mkdirSync(path.dirname(GENERATED_DIGEST_FILE), { recursive: true });
  fs.writeFileSync(GENERATED_DIGEST_FILE, `${digest}\n`, "utf-8");
}

function ensureExplorerDataSync(force = false): void {
  const currentDigest = computeExplorerInputsDigest(REPO_ROOT);
  if (!force && !isExplorerDataStale(currentDigest)) return;
  fs.mkdirSync(path.dirname(GENERATED_DATA_FILE), { recursive: true });
  execFileSync(
    "python3",
    [EXTRACTOR_SCRIPT, "--out", GENERATED_DATA_FILE],
    {
      cwd: DOCS_APP_DIR,
      stdio: "inherit",
    },
  );
  writeInputsDigest(computeExplorerInputsDigest(REPO_ROOT));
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

      server.watcher.add([
        path.join(REPO_ROOT, "docs/zh"),
        path.join(REPO_ROOT, "forgecruise"),
        path.join(REPO_ROOT, "web/src"),
        path.join(REPO_ROOT, "tests"),
        EXTRACTOR_SCRIPT,
      ]);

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
              writeInputsDigest(computeExplorerInputsDigest(REPO_ROOT));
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
        if (!isWatchedExplorerInput(REPO_ROOT, changedPath)) return;
        if (debounceTimer) clearTimeout(debounceTimer);
        debounceTimer = setTimeout(() => {
          debounceTimer = null;
          triggerExtract();
        }, 350);
      };

      server.watcher.on("change", scheduleExtract);
      server.watcher.on("add", scheduleExtract);
      server.watcher.on("unlink", scheduleExtract);

      server.middlewares.use(
        createExplorerMiddleware({
          repoRoot: REPO_ROOT,
          generatedDataFile: GENERATED_DATA_FILE,
          ensureExplorerDataSync: () => ensureExplorerDataSync(false),
        }),
      );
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
    host: "127.0.0.1",
    port: 5175,
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/testSetup.ts"],
  },
});
