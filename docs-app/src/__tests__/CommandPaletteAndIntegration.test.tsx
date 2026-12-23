import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { App } from "../App";
import { loadRealExplorerData } from "./realDataHelper";

const TESTS_DIR = path.dirname(fileURLToPath(import.meta.url));
const DOCS_APP_SRC_DIR = path.resolve(TESTS_DIR, "..");

function collectSourceFiles(dir: string): string[] {
  const out: string[] = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.name.startsWith(".") || entry.name === "__tests__") continue;
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...collectSourceFiles(full));
    } else if (/\.(ts|tsx|css)$/.test(entry.name)) {
      out.push(full);
    }
  }
  return out;
}

describe("End-to-end Explorer integration against real .generated/explorer-data.json", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.history.replaceState(null, "", "/");
    document.documentElement.dataset.theme = "";
  });

  afterEach(() => {
    cleanup();
  });

  it("OverviewView renders compact SystemPanoramaCanvas + live metrics (6 tours, 4 traces) and loop CTA / quick-jump cards navigate cleanly", () => {
    const data = loadRealExplorerData();
    render(
      <App initialData={data} initialMeta={{ repoRoot: "", mode: "static" }} />,
    );

    expect(screen.getByTestId("system-panorama-canvas")).toHaveAttribute(
      "data-mode",
      "compact",
    );
    expect(screen.getByTestId("overview-metric-tours")).toHaveTextContent("6 条");
    expect(screen.getByTestId("overview-metric-traces")).toHaveTextContent("4 条");
    expect(screen.getByTestId("overview-tours-grid")).toHaveTextContent(
      "三层收敛审查体系",
    );
    expect(screen.getByTestId("overview-traces-grid")).toHaveTextContent(
      "四道高杠杆人工门控",
    );

    // Highlight loop 2 on Overview panorama and click jump-to-tour CTA
    fireEvent.click(screen.getByTestId("panorama-loop-pill-loop-2"));
    fireEvent.click(screen.getByTestId("panorama-jump-tour-cta"));
    expect(screen.getByTestId("tours-theater")).toBeInTheDocument();
    expect(window.location.search).toContain("tour=tour-02-review-poc");

    // Return to Overview and quick-jump into a specific real Golden Trace
    fireEvent.click(screen.getByTestId("nav-tab-overview"));
    fireEvent.click(
      screen.getByTestId("overview-trace-card-trace-human-gates"),
    );
    expect(screen.getByTestId("trace-player-view")).toBeInTheDocument();
    expect(window.location.search).toContain("view=traces");
    expect(window.location.search).toContain("trace=trace-human-gates");
  });

  it("ArchitectureView L2 separates real Python (25) / Web (15) / Bridge views and supports 1-Hop focus", () => {
    const data = loadRealExplorerData();
    window.history.replaceState(null, "", "/?view=architecture&zoom=graph");
    render(
      <App initialData={data} initialMeta={{ repoRoot: "", mode: "static" }} />,
    );

    expect(screen.getByTestId("runtime-tab-python")).toHaveTextContent("25");
    expect(screen.getByTestId("runtime-tab-web")).toHaveTextContent("15");
    expect(
      screen.getByTestId("arch-node-forgecruise/engine.py"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("arch-node-web/src/App.tsx"),
    ).not.toBeInTheDocument();

    // Switch to 1-Hop neighborhood focus
    fireEvent.click(screen.getByTestId("focus-mode-neighborhood"));
    expect(screen.getByTestId("architecture-graph")).toHaveAttribute(
      "data-focus-mode",
      "neighborhood",
    );
    expect(window.location.search).toContain("focus=neighborhood");

    // Switch to Cross-Stack Bridge view
    fireEvent.click(screen.getByTestId("runtime-tab-bridge"));
    expect(screen.getByTestId("arch-node-forgecruise/api/app.py")).toBeInTheDocument();
    expect(screen.getByTestId("arch-node-web/src/api/client.ts")).toBeInTheDocument();
  });

  it("ToursView loads all 6 real dual-granularity tours and expands real deep_dives cleanly", () => {
    const data = loadRealExplorerData();
    expect(data.tours).toHaveLength(6);

    window.history.replaceState(null, "", "/?view=tours");
    render(
      <App initialData={data} initialMeta={{ repoRoot: "", mode: "static" }} />,
    );

    expect(screen.getByTestId("tours-theater")).toBeInTheDocument();

    // Switch to Tour 2 and expand its first real deep dive
    const tour2 = data.tours.find((t) => t.id === "tour-02-review-poc");
    expect(tour2).toBeDefined();
    const firstDeepDiveStep = tour2!.steps.find((s) => s.deep_dives.length > 0);
    expect(firstDeepDiveStep).toBeDefined();
    const firstDeepDive = firstDeepDiveStep!.deep_dives[0];

    fireEvent.click(screen.getByRole("button", { name: new RegExp(tour2!.title.slice(0, 12)) }));
    fireEvent.click(
      screen.getByRole("button", {
        name: new RegExp(firstDeepDiveStep!.title.slice(0, 10)),
      }),
    );
    fireEvent.click(
      screen.getByTestId(`deep-dive-toggle-${firstDeepDive.id}`),
    );
    expect(
      screen.getByTestId(`deep-dive-body-${firstDeepDive.id}`),
    ).toBeInTheDocument();
    expect(window.location.search).toContain(`detail=${firstDeepDive.id}`);
  });

  it("CommandPalette opens on Ctrl+K, filters symbols/deep-dives/configs/traces, and navigates with URL sync", () => {
    const data = loadRealExplorerData();
    render(
      <App initialData={data} initialMeta={{ repoRoot: "", mode: "static" }} />,
    );

    // Open via Ctrl+K and search for a real Python symbol
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = screen.getByTestId("command-palette-input");
    fireEvent.change(input, { target: { value: "evaluate_path_boundaries" } });

    const results = screen.getByTestId("command-palette-results");
    expect(results).toHaveTextContent("evaluate_path_boundaries");

    // Keyboard Enter selects top match and navigates to ArchitectureView with symbol spotlight
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.queryByTestId("command-palette-modal")).not.toBeInTheDocument();
    expect(screen.getByTestId("module-inspector-drawer")).toBeInTheDocument();
    expect(screen.getByTestId("code-spotlight")).toHaveTextContent(
      "evaluate_path_boundaries",
    );
    expect(window.location.search).toContain("view=architecture");
    expect(window.location.search).toContain(
      "module=forgecruise%2Fworkspace.py",
    );

    // Open via Cmd+K, search for a config key -> PolicyLabView configs tab
    fireEvent.keyDown(window, { key: "k", metaKey: true });
    const input2 = screen.getByTestId("command-palette-input");
    fireEvent.change(input2, { target: { value: "poc_inconclusive_policy" } });
    fireEvent.keyDown(input2, { key: "Enter" });
    expect(screen.getByTestId("policy-lab-view")).toBeInTheDocument();
    expect(screen.getByTestId("ref-panel-configs")).toHaveTextContent(
      "poc_inconclusive_policy",
    );
    expect(window.location.search).toContain("view=contracts");

    // Open again, search for a real deep_dive branch -> ToursView with expanded deep dive
    const firstTour = data.tours[0];
    const stepWithDive = firstTour.steps.find((s) => s.deep_dives.length > 0)!;
    const dive = stepWithDive.deep_dives[0];
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input3 = screen.getByTestId("command-palette-input");
    fireEvent.change(input3, { target: { value: dive.id } });
    fireEvent.keyDown(input3, { key: "ArrowDown" });
    fireEvent.keyDown(input3, { key: "ArrowUp" });
    fireEvent.keyDown(input3, { key: "Enter" });
    expect(screen.getByTestId("tours-theater")).toBeInTheDocument();
    expect(screen.getByTestId(`deep-dive-body-${dive.id}`)).toBeInTheDocument();
    expect(window.location.search).toContain(`detail=${dive.id}`);
  });

  it("restores trace cursor and policy lab state directly from URL query parameters", () => {
    const data = loadRealExplorerData();
    window.history.replaceState(
      null,
      "",
      "/?view=traces&trace=trace-concurrent-merge-queue&cursor=4",
    );
    render(
      <App initialData={data} initialMeta={{ repoRoot: "", mode: "static" }} />,
    );

    expect(screen.getByTestId("trace-player-view")).toBeInTheDocument();
    expect(
      screen.getByTestId("trace-selector-trace-concurrent-merge-queue"),
    ).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("trace-cursor-badge")).toHaveTextContent(
      "事件 5 / 23",
    );

    cleanup();
    window.history.replaceState(
      null,
      "",
      "/?view=contracts&lab=api&policy=epistemic",
    );
    render(
      <App initialData={data} initialMeta={{ repoRoot: "", mode: "static" }} />,
    );
    expect(screen.getByTestId("policy-lab-view")).toBeInTheDocument();
    expect(screen.getByTestId("sim-epistemic-panel")).toBeInTheDocument();
    expect(screen.getByTestId("epistemic-routing-diagram")).toBeInTheDocument();
    expect(screen.getByTestId("ref-panel-api")).toBeInTheDocument();
  });

  it("integrates upgraded TracePlayer Live HUD/Funnel and PolicyLab GatePipeline/Curated Configs end-to-end", () => {
    const data = loadRealExplorerData();
    window.history.replaceState(
      null,
      "",
      "/?view=traces&trace=trace-review-convergence-poc",
    );
    render(
      <App initialData={data} initialMeta={{ repoRoot: "", mode: "static" }} />,
    );

    expect(screen.getByTestId("trace-live-hud")).toBeInTheDocument();
    expect(screen.getByTestId("review-funnel-diagram")).toBeInTheDocument();
    expect(screen.getByTestId("trace-epistemic-proof")).toHaveTextContent(
      "[LES-001]",
    );
    expect(screen.getByTestId("trace-cursor-badge")).toHaveTextContent(
      "事件 3 / 11",
    );

    // Navigate to Policy Lab via topbar tab
    fireEvent.click(screen.getByTestId("nav-tab-contracts"));
    expect(screen.getByTestId("gate-pipeline-diagram")).toBeInTheDocument();
    expect(screen.getByTestId("config-visible-count")).toHaveTextContent(
      "当前显示 16 / 219 项",
    );
  });

  it("enforces docs-app naming & hygiene guardrails (zero legacy tags, zero workstation paths, zero write endpoints)", () => {
    const data = loadRealExplorerData();
    for (const route of data.api_routes) {
      expect(route.method).toBe("GET");
      expect(route.read_only).toBe(true);
    }

    const legacyPatterns: RegExp[] = [
      new RegExp("Plan" + "Ferry", "i"),
      new RegExp("/v" + "1/"),
      new RegExp("policy-v" + "1", "i"),
      new RegExp("policy-v" + "2", "i"),
      new RegExp("0\\.5\\s*Al" + "pha", "i"),
    ];
    const homePrefix = "/" + "home" + "/";

    const files = collectSourceFiles(DOCS_APP_SRC_DIR);
    expect(files.length).toBeGreaterThan(8);
    for (const filePath of files) {
      const content = fs.readFileSync(filePath, "utf-8");
      expect(content).not.toContain(homePrefix);
      for (const pattern of legacyPatterns) {
        expect(pattern.test(content)).toBe(false);
      }
    }
  });
});
