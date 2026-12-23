import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type {
  ArchitectureFocusMode,
  ArchitectureRuntime,
  ArchitectureZoom,
  PanoramaLoopId,
} from "../utils/urlState";
import { ArchitectureView } from "../views/ArchitectureView";
import { createFixtureExplorerData } from "./fixtures";

function ArchitectureHarness({
  initialZoom = "panorama",
  initialModule = "",
  initialRuntime = "python",
  initialFocus = "swimlane",
  initialLoop = "",
  devMode = false,
  onJumpToTour = vi.fn(),
}: {
  initialZoom?: ArchitectureZoom;
  initialModule?: string;
  initialRuntime?: ArchitectureRuntime;
  initialFocus?: ArchitectureFocusMode;
  initialLoop?: PanoramaLoopId;
  devMode?: boolean;
  onJumpToTour?: (tourId: string) => void;
}) {
  const data = createFixtureExplorerData();
  const [zoom, setZoom] = useState<ArchitectureZoom>(initialZoom);
  const [runtime, setRuntime] = useState<ArchitectureRuntime>(initialRuntime);
  const [focusMode, setFocusMode] =
    useState<ArchitectureFocusMode>(initialFocus);
  const [loop, setLoop] = useState<PanoramaLoopId>(initialLoop);
  const [selectedModule, setSelectedModule] = useState<string>(initialModule);

  return (
    <ArchitectureView
      domains={data.domains}
      modules={data.modules}
      edges={data.edges}
      tours={data.tours}
      zoom={zoom}
      runtime={runtime}
      focusMode={focusMode}
      activeLoop={loop}
      selectedModulePath={selectedModule}
      theme="light"
      explorerMeta={
        devMode
          ? { repoRoot: "/workspace/demo-repo", mode: "dev" }
          : { repoRoot: "", mode: "static" }
      }
      onZoomChange={setZoom}
      onRuntimeChange={setRuntime}
      onFocusModeChange={setFocusMode}
      onLoopChange={setLoop}
      onSelectModule={setSelectedModule}
      onJumpToTour={onJumpToTour}
    />
  );
}

describe("ArchitectureView", () => {
  afterEach(() => {
    cleanup();
  });

  it("renders L1 interactive SystemPanoramaCanvas with Epistemic Firewall, loop highlighting, and jump-to-tour CTA", () => {
    const onJumpToTour = vi.fn();
    render(<ArchitectureHarness onJumpToTour={onJumpToTour} />);

    expect(screen.getByTestId("architecture-panorama")).toBeInTheDocument();
    const panorama = screen.getByTestId("system-panorama-canvas");
    expect(panorama).toHaveAttribute("data-mode", "full");
    expect(panorama).toHaveAttribute("data-active-loop", "all");

    // Physical Epistemic Firewall & blocked marker
    expect(screen.getByTestId("panorama-epistemic-firewall")).toBeInTheDocument();
    expect(
      screen.getByTestId("panorama-lessons-blocked-marker"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/SQLite WAL RuntimeStore & Monotonic Event Broker/),
    ).toBeInTheDocument();

    // Activate Loop 2 (3-Layer Review + PoC)
    fireEvent.click(screen.getByTestId("panorama-loop-pill-loop-2"));
    expect(panorama).toHaveAttribute("data-active-loop", "loop-2");
    expect(screen.getByTestId("panorama-zone-review")).toHaveAttribute(
      "data-loop-active",
      "true",
    );
    expect(screen.getByTestId("panorama-zone-cli")).toHaveAttribute(
      "data-loop-active",
      "false",
    );

    // 1-click jump to tour CTA
    fireEvent.click(screen.getByTestId("panorama-jump-tour-cta"));
    expect(onJumpToTour).toHaveBeenCalledWith("tour-autonomous-loop");

    // Secondary collapsible 5-domain quick index
    expect(screen.getByTestId("domain-card-domain-surface")).toBeInTheDocument();
    expect(
      screen.getByTestId("domain-card-domain-control-plane"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("toggle-module-index"));
    expect(
      screen.getByTestId("panorama-module-forgecruise/engine.py"),
    ).toBeInTheDocument();

    // Switch to L2
    fireEvent.click(screen.getByRole("tab", { name: /L2 模块依赖图/ }));
    expect(screen.getByTestId("architecture-graph")).toBeInTheDocument();
    expect(
      screen.getByTestId("arch-node-forgecruise/engine.py"),
    ).toBeInTheDocument();
  });

  it("separates Python / Web / Bridge runtimes cleanly and supports base-edge noise filter", () => {
    render(<ArchitectureHarness initialZoom="graph" />);

    const graph = screen.getByTestId("architecture-graph");
    expect(graph).toHaveAttribute("data-runtime", "python");

    // Default Python view excludes Web clutter
    expect(
      screen.getByTestId("arch-node-forgecruise/engine.py"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("arch-node-web/src/App.tsx"),
    ).not.toBeInTheDocument();

    // Base-edge noise reduction filter toggles cleanly
    const baseFilterBtn = screen.getByTestId("toggle-base-edges-filter");
    expect(baseFilterBtn).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(baseFilterBtn);
    expect(baseFilterBtn).toHaveAttribute("aria-pressed", "false");

    // Switch to Web runtime
    fireEvent.click(screen.getByTestId("runtime-tab-web"));
    expect(graph).toHaveAttribute("data-runtime", "web");
    expect(screen.getByTestId("arch-node-web/src/App.tsx")).toBeInTheDocument();
    expect(
      screen.queryByTestId("arch-node-forgecruise/engine.py"),
    ).not.toBeInTheDocument();

    // Switch to Cross-Stack Bridge runtime
    fireEvent.click(screen.getByTestId("runtime-tab-bridge"));
    expect(graph).toHaveAttribute("data-runtime", "bridge");
    expect(screen.getByTestId("arch-node-web/src/App.tsx")).toBeInTheDocument();
    expect(
      screen.getByTestId("arch-node-forgecruise/engine.py"),
    ).toBeInTheDocument();
  });

  it("highlights inbound callers and outbound imports and switches into 1-Hop Neighborhood Focus mode", () => {
    render(
      <ArchitectureHarness
        initialZoom="graph"
        initialModule="forgecruise/engine.py"
      />,
    );

    expect(
      screen.getByTestId("arch-node-forgecruise/engine.py"),
    ).toHaveAttribute("data-relation", "selected");
    expect(
      screen.getByTestId("arch-node-forgecruise/cli/main.py"),
    ).toHaveAttribute("data-relation", "inbound");
    expect(
      screen.getByTestId("arch-node-forgecruise/workspace.py"),
    ).toHaveAttribute("data-relation", "outbound");
    expect(
      screen.getByTestId("arch-node-forgecruise/review.py"),
    ).toHaveAttribute("data-relation", "outbound");

    // Enter 1-Hop Neighborhood Focus mode
    fireEvent.click(screen.getByTestId("btn-focus-1hop"));
    expect(screen.getByTestId("architecture-graph")).toHaveAttribute(
      "data-focus-mode",
      "neighborhood",
    );
    expect(
      screen.getByTestId("arch-node-forgecruise/engine.py"),
    ).toHaveAttribute("data-relation", "selected");
    expect(
      screen.getByTestId("arch-node-forgecruise/cli/main.py"),
    ).toHaveAttribute("data-relation", "inbound");
    expect(
      screen.getByTestId("arch-node-forgecruise/workspace.py"),
    ).toHaveAttribute("data-relation", "outbound");

    // Exit back to full swimlane mode
    fireEvent.click(screen.getByTestId("btn-exit-1hop"));
    expect(screen.getByTestId("architecture-graph")).toHaveAttribute(
      "data-focus-mode",
      "swimlane",
    );
  });

  it("filters L2 Python modules by domain lane and search query", () => {
    render(<ArchitectureHarness initialZoom="graph" />);

    fireEvent.click(
      screen.getByRole("button", { name: /三层收敛审查与认识论隔离墙/ }),
    );
    expect(
      screen.getByTestId("arch-node-forgecruise/review.py"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("arch-node-forgecruise/cli/main.py"),
    ).not.toBeInTheDocument();

    // Clear domain filter and search
    fireEvent.click(screen.getByRole("button", { name: /全部 5 领域/ }));
    const searchInput = screen.getByLabelText("搜索模块");
    fireEvent.change(searchInput, { target: { value: "workspace" } });
    expect(
      screen.getByTestId("arch-node-forgecruise/workspace.py"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("arch-node-forgecruise/engine.py"),
    ).not.toBeInTheDocument();
  });

  it("opens L3 Module Profile & Symbol Inspector drawer from panorama SVG zone with CodeSpotlight and tour jump", async () => {
    const onJumpToTour = vi.fn();
    const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValue({ ok: false } as Response);
    try {
      render(<ArchitectureHarness devMode onJumpToTour={onJumpToTour} />);

      // Click WorkflowEngine SVG zone directly in L1 panorama
      fireEvent.click(screen.getByTestId("panorama-zone-engine"));

      const drawer = screen.getByTestId("module-inspector-drawer");
      expect(drawer).toBeInTheDocument();
      expect(drawer).toHaveTextContent("自主编排双状态机与合并队列内核");
      expect(drawer).toHaveTextContent("编码结束后先做确定性路径边界校验");

      // Select a symbol and verify inline compact CodeSpotlight preview
      fireEvent.click(screen.getByTestId("symbol-item-WorkflowEngine.tick"));
      await waitFor(() => {
        const spotlight = screen.getByTestId("code-spotlight");
        expect(spotlight).toHaveTextContent("WorkflowEngine.tick");
        expect(spotlight).toHaveTextContent("Open in IDE");
      });

      // Jump to linked walkthrough tour
      fireEvent.click(
        screen.getByRole("button", { name: /单 Spec 全自动闭环与边界守卫/ }),
      );
      expect(onJumpToTour).toHaveBeenCalledWith("tour-autonomous-loop");
    } finally {
      fetchSpy.mockRestore();
    }
  });
});
