import fs from "node:fs";
import type { IncomingMessage, ServerResponse } from "node:http";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  computeExplorerInputsDigest,
  createExplorerMiddleware,
  MAX_SNIPPET_FILE_BYTES,
  MAX_SNIPPET_RESPONSE_BYTES,
  readSafeLocalSnippet,
} from "../../server/explorerServer";

interface MockResponseState {
  statusCode: number;
  headers: Record<string, string>;
  body: string;
}

function invokeMiddleware(
  mw: ReturnType<typeof createExplorerMiddleware>,
  reqOpts: { url: string; method?: string; host?: string; origin?: string },
): { handled: boolean; res: MockResponseState } {
  const headers: Record<string, string> = {};
  if (reqOpts.host !== undefined) headers.host = reqOpts.host;
  if (reqOpts.origin !== undefined) headers.origin = reqOpts.origin;
  const req = {
    url: reqOpts.url,
    method: reqOpts.method ?? "GET",
    headers,
  } as unknown as IncomingMessage;

  const state: MockResponseState = { statusCode: 200, headers: {}, body: "" };
  let nextCalled = false;
  const res = {
    set statusCode(code: number) {
      state.statusCode = code;
    },
    get statusCode() {
      return state.statusCode;
    },
    setHeader(name: string, value: string) {
      state.headers[name.toLowerCase()] = String(value);
    },
    end(chunk?: string) {
      if (chunk) state.body += chunk;
    },
  } as unknown as ServerResponse;

  mw(req, res, () => {
    nextCalled = true;
  });
  return { handled: !nextCalled, res: state };
}

describe("explorerServer dev middleware security & cache invalidation", () => {
  const tmpDirs: string[] = [];

  function makeTempRepo(): { repoRoot: string; outsideRoot: string } {
    const base = fs.mkdtempSync(path.join(os.tmpdir(), "fc-explorer-srv-"));
    tmpDirs.push(base);
    const repoRoot = path.join(base, "repo");
    const outsideRoot = path.join(base, "outside");
    fs.mkdirSync(path.join(repoRoot, "forgecruise"), { recursive: true });
    fs.mkdirSync(path.join(repoRoot, "tests/unit"), { recursive: true });
    fs.mkdirSync(path.join(repoRoot, "web/src"), { recursive: true });
    fs.mkdirSync(path.join(repoRoot, "docs/zh"), { recursive: true });
    fs.mkdirSync(path.join(repoRoot, ".forgecruise"), { recursive: true });
    fs.mkdirSync(outsideRoot, { recursive: true });

    fs.writeFileSync(
      path.join(repoRoot, "forgecruise/demo.py"),
      "line1 = 1\nline2 = 2\nline3 = 3\n",
      "utf-8",
    );
    fs.writeFileSync(
      path.join(repoRoot, "tests/unit/test_demo.py"),
      "def test_ok():\n    assert True\n",
      "utf-8",
    );
    fs.writeFileSync(
      path.join(repoRoot, ".forgecruise/config.yaml"),
      "secret: should-never-be-served\n",
      "utf-8",
    );
    fs.writeFileSync(
      path.join(repoRoot, "local-notes.md"),
      "# outside allowed prefixes\n",
      "utf-8",
    );
    fs.writeFileSync(
      path.join(outsideRoot, "secret.py"),
      "SECRET = 'do-not-leak'\n",
      "utf-8",
    );
    return { repoRoot, outsideRoot };
  }

  afterEach(() => {
    while (tmpDirs.length > 0) {
      const dir = tmpDirs.pop();
      if (dir) fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("rejects non-loopback Host, non-loopback Origin, and non-GET methods on all 3 endpoints", () => {
    const { repoRoot } = makeTempRepo();
    const dataFile = path.join(repoRoot, ".generated/explorer-data.json");
    fs.mkdirSync(path.dirname(dataFile), { recursive: true });
    fs.writeFileSync(dataFile, '{"schema_version":"1.0"}', "utf-8");

    const mw = createExplorerMiddleware({
      repoRoot,
      generatedDataFile: dataFile,
      ensureExplorerDataSync: () => {},
    });

    for (const url of [
      "/__explorer/meta",
      "/__explorer/snippet?file=forgecruise/demo.py&start=1&end=2",
      "/explorer-data.json",
    ]) {
      const badHost = invokeMiddleware(mw, { url, host: "evil.example:5175" });
      expect(badHost.handled).toBe(true);
      expect(badHost.res.statusCode).toBe(403);

      const badOrigin = invokeMiddleware(mw, {
        url,
        host: "127.0.0.1:5175",
        origin: "https://evil.example",
      });
      expect(badOrigin.res.statusCode).toBe(403);

      const badMethod = invokeMiddleware(mw, {
        url,
        method: "POST",
        host: "127.0.0.1:5175",
      });
      expect(badMethod.res.statusCode).toBe(405);

      const goodLocal = invokeMiddleware(mw, {
        url,
        host: "localhost:5175",
        origin: "http://localhost:5175",
      });
      expect(goodLocal.res.statusCode).toBe(200);
    }
  });

  it("blocks symlinks escaping repo, hidden configs, dotdot traversal, and unallowed prefixes", () => {
    const { repoRoot, outsideRoot } = makeTempRepo();

    // Symlink file pointing outside repo
    fs.symlinkSync(
      path.join(outsideRoot, "secret.py"),
      path.join(repoRoot, "forgecruise/escape_link.py"),
    );
    // Symlink directory pointing outside repo
    fs.symlinkSync(outsideRoot, path.join(repoRoot, "forgecruise/escape_dir"));

    const ok = readSafeLocalSnippet(repoRoot, "forgecruise/demo.py", 1, 2, 1);
    expect(ok.ok).toBe(true);
    if (ok.ok) {
      expect(ok.payload.snippet).toContain("line1 = 1");
    }

    expect(
      readSafeLocalSnippet(repoRoot, "../outside/secret.py", 1, 2, 0).ok,
    ).toBe(false);
    expect(
      readSafeLocalSnippet(repoRoot, "forgecruise/escape_link.py", 1, 2, 0).ok,
    ).toBe(false);
    expect(
      readSafeLocalSnippet(
        repoRoot,
        "forgecruise/escape_dir/secret.py",
        1,
        2,
        0,
      ).ok,
    ).toBe(false);
    expect(
      readSafeLocalSnippet(repoRoot, ".forgecruise/config.yaml", 1, 2, 0).ok,
    ).toBe(false);
    expect(readSafeLocalSnippet(repoRoot, "local-notes.md", 1, 2, 0).ok).toBe(
      false,
    );
  });

  it("validates strict integer line params and enforces file/response byte caps", () => {
    const { repoRoot } = makeTempRepo();
    const dataFile = path.join(repoRoot, ".generated/explorer-data.json");
    fs.mkdirSync(path.dirname(dataFile), { recursive: true });
    fs.writeFileSync(dataFile, "{}", "utf-8");

    const mw = createExplorerMiddleware({
      repoRoot,
      generatedDataFile: dataFile,
      ensureExplorerDataSync: () => {},
    });

    const invalidStart = invokeMiddleware(mw, {
      url: "/__explorer/snippet?file=forgecruise/demo.py&start=abc",
      host: "127.0.0.1:5175",
    });
    expect(invalidStart.res.statusCode).toBe(400);

    const invalidCtx = invokeMiddleware(mw, {
      url: "/__explorer/snippet?file=forgecruise/demo.py&start=1&context=99",
      host: "127.0.0.1:5175",
    });
    expect(invalidCtx.res.statusCode).toBe(400);

    // Oversized file -> 413
    fs.writeFileSync(
      path.join(repoRoot, "forgecruise/huge.py"),
      "x".repeat(MAX_SNIPPET_FILE_BYTES + 128),
      "utf-8",
    );
    const hugeRes = readSafeLocalSnippet(
      repoRoot,
      "forgecruise/huge.py",
      1,
      1,
      0,
    );
    expect(hugeRes.ok).toBe(false);
    if (!hugeRes.ok) expect(hugeRes.status).toBe(413);

    // Single very wide line -> bounded response bytes + truncated=true
    fs.writeFileSync(
      path.join(repoRoot, "forgecruise/wide.py"),
      `${"a".repeat(MAX_SNIPPET_RESPONSE_BYTES + 1024)}\nline2\n`,
      "utf-8",
    );
    const wideRes = readSafeLocalSnippet(
      repoRoot,
      "forgecruise/wide.py",
      1,
      2,
      0,
    );
    expect(wideRes.ok).toBe(true);
    if (wideRes.ok) {
      expect(wideRes.payload.truncated).toBe(true);
      expect(Buffer.byteLength(wideRes.payload.snippet, "utf-8")).toBeLessThanOrEqual(
        MAX_SNIPPET_RESPONSE_BYTES,
      );
    }
  });

  it("invalidates inputs digest on tests/ & web/src/ additions, edits, and deletions", () => {
    const { repoRoot } = makeTempRepo();
    const d0 = computeExplorerInputsDigest(repoRoot);

    const extraTest = path.join(repoRoot, "tests/unit/test_extra.py");
    fs.writeFileSync(extraTest, "def test_x(): pass\n", "utf-8");
    const d1 = computeExplorerInputsDigest(repoRoot);
    expect(d1).not.toBe(d0);

    const extraWeb = path.join(repoRoot, "web/src/Widget.tsx");
    fs.writeFileSync(extraWeb, "export const W = () => null;\n", "utf-8");
    const d2 = computeExplorerInputsDigest(repoRoot);
    expect(d2).not.toBe(d1);

    // Deletion also changes digest cleanly (unlike max-mtime)
    fs.unlinkSync(extraTest);
    const d3 = computeExplorerInputsDigest(repoRoot);
    expect(d3).not.toBe(d2);
  });
});
