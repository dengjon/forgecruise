import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ArchitectureZoom } from "../utils/urlState";
import { ArchitectureView } from "../views/ArchitectureView";
import { createFixtureExplorerData } from "./fixtures";

function ArchitectureHarness({
  initialZoom = "panorama",
  initialModule = "",
  devMode = false,
  onJumpToTour = vi.fn(),
}: {
  initialZoom?: ArchitectureZoom;
  initialModule?: string;
  devMode?: boolean;
  onJumpToTour?: (tourId: string) => void;
}) {
  const data = createFixtureExplorerData();
  const [zoom, setZoom] = useState<ArchitectureZoom>(initialZoom);
  const [selectedModule, setSelectedModule] = useState<string>(initialModule);

  return (
    <ArchitectureView
      domains={data.domains}
      modules={data.modules}
      edges={data.edges}
      tours={data.tours}
      zoom={zoom}
      selectedModulePath={selectedModule}
      theme="light"
      explorerMeta={
        devMode
          ? { repoRoot: "/workspace/demo-repo", mode: "dev" }
          : { repoRoot: "", mode: "static" }
      }
      onZoomChange={setZoom}
      onSelectModule={setSelectedModule}
      onJumpToTour={onJumpToTour}
    />
  );
}

describe("ArchitectureView", () => {
  afterEach(() => {
    cleanup();
  });

  it("renders L1 5-domain panorama with 4 boundary walls and switches cleanly to L2 graph", () => {
    render(<ArchitectureHarness />);

    expect(screen.getByTestId("architecture-panorama")).toBeInTheDocument();
    expect(screen.getByTestId("domain-card-domain-surface")).toBeInTheDocument();
    expect(screen.getByTestId("domain-card-domain-control-plane")).toBeInTheDocument();
    expect(screen.getByTestId("domain-card-domain-sandbox-adapters")).toBeInTheDocument();
    expect(screen.getByTestId("domain-card-domain-review-isolation")).toBeInTheDocument();
    expect(
      screen.getByTestId("domain-card-domain-observability-harness"),
    ).toBeInTheDocument();

    // Boundary wall callouts
    expect(screen.getByText(/单一状态变更面（Single Mutation Surface）/)).toBeInTheDocument();
    expect(screen.getByText(/认识论隔离墙（Epistemic Firewall/)).toBeInTheDocument();
    expect(screen.getByText(/只读观测边界（Read-Only API Boundary）/)).toBeInTheDocument();

    // Switch to L2
    fireEvent.click(screen.getByRole("tab", { name: /L2 模块依赖图/ }));
    expect(screen.getByTestId("architecture-graph")).toBeInTheDocument();
    expect(screen.getByTestId("arch-node-forgecruise/engine.py")).toBeInTheDocument();
  });

  it("highlights inbound callers and outbound imports while dimming unrelated nodes on selection", () => {
    render(
      <ArchitectureHarness
        initialZoom="graph"
        initialModule="forgecruise/engine.py"
      />,
    );

    expect(screen.getByTestId("arch-node-forgecruise/engine.py")).toHaveAttribute(
      "data-relation",
      "selected",
    );
    expect(screen.getByTestId("arch-node-forgecruise/cli/main.py")).toHaveAttribute(
      "data-relation",
      "inbound",
    );
    expect(screen.getByTestId("arch-node-forgecruise/workspace.py")).toHaveAttribute(
      "data-relation",
      "outbound",
    );
    expect(screen.getByTestId("arch-node-forgecruise/review.py")).toHaveAttribute(
      "data-relation",
      "outbound",
    );
    expect(screen.getByTestId("arch-node-web/src/App.tsx")).toHaveAttribute(
      "data-relation",
      "dimmed",
    );
  });

  it("filters L2 modules by domain, runtime layer, and search query", () => {
    render(<ArchitectureHarness initialZoom="graph" />);

    // Filter to Web layer
    fireEvent.click(screen.getByRole("button", { name: "Web" }));
    expect(screen.getByTestId("arch-node-web/src/App.tsx")).toBeInTheDocument();
    expect(
      screen.queryByTestId("arch-node-forgecruise/engine.py"),
    ).not.toBeInTheDocument();

    // Back to All and filter by domain
    fireEvent.click(screen.getByRole("button", { name: "全部" }));
    fireEvent.click(screen.getByRole("button", { name: /三层收敛审查与认识论隔离墙/ }));
    expect(screen.getByTestId("arch-node-forgecruise/review.py")).toBeInTheDocument();
    expect(
      screen.queryByTestId("arch-node-forgecruise/cli/main.py"),
    ).not.toBeInTheDocument();

    // Clear domain filter and search
    fireEvent.click(screen.getByRole("button", { name: /全部领域/ }));
    const searchInput = screen.getByLabelText("搜索模块");
    fireEvent.change(searchInput, { target: { value: "workspace" } });
    expect(screen.getByTestId("arch-node-forgecruise/workspace.py")).toBeInTheDocument();
    expect(
      screen.queryByTestId("arch-node-forgecruise/engine.py"),
    ).not.toBeInTheDocument();
  });

  it("opens L3 Module Profile & Symbol Inspector drawer with CodeSpotlight and tour jump", async () => {
    const onJumpToTour = vi.fn();
    const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValue({ ok: false } as Response);
    try {
      render(<ArchitectureHarness devMode onJumpToTour={onJumpToTour} />);

      // Click engine module from L1 panorama
      fireEvent.click(screen.getByTestId("panorama-module-forgecruise/engine.py"));

      const drawer = screen.getByTestId("module-inspector-drawer");
      expect(drawer).toBeInTheDocument();
      expect(drawer).toHaveTextContent("自主编排双状态机与合并队列内核");
      expect(drawer).toHaveTextContent("编码结束后先做确定性路径边界校验");

      // Select a symbol and verify inline CodeSpotlight preview
      fireEvent.click(screen.getByTestId("symbol-item-WorkflowEngine.tick"));
      await waitFor(() => {
        const spotlight = screen.getByTestId("code-spotlight");
        expect(spotlight).toHaveTextContent("WorkflowEngine.tick");
        expect(spotlight).toHaveTextContent("Open in IDE");
      });

      // Jump to linked walkthrough tour
      fireEvent.click(screen.getByRole("button", { name: /单 Spec 全自动闭环与边界守卫/ }));
      expect(onJumpToTour).toHaveBeenCalledWith("tour-autonomous-loop");
    } finally {
      fetchSpy.mockRestore();
    }
  });
});
