import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { TourDocument } from "../types/explorer";
import { ToursView } from "../views/ToursView";
import { SAMPLE_TOUR } from "./fixtures";

function ToursHarness({
  tours = [SAMPLE_TOUR],
  onJumpToModule = vi.fn(),
  onGoToArchitecture = vi.fn(),
}: {
  tours?: TourDocument[];
  onJumpToModule?: (modulePath: string) => void;
  onGoToArchitecture?: () => void;
}) {
  const [tourId, setTourId] = useState(tours[0]?.id ?? "");
  const [stepId, setStepId] = useState(tours[0]?.steps[0]?.id ?? "");
  const [detailId, setDetailId] = useState("");

  return (
    <ToursView
      tours={tours}
      selectedTourId={tourId}
      selectedStepId={stepId}
      selectedDetailId={detailId}
      theme="light"
      explorerMeta={{ repoRoot: "", mode: "static" }}
      onSelectTour={(id) => {
        setTourId(id);
        setStepId("");
        setDetailId("");
      }}
      onSelectStep={(id) => {
        setStepId(id);
        setDetailId("");
      }}
      onSelectDetail={setDetailId}
      onJumpToModule={onJumpToModule}
      onGoToArchitecture={onGoToArchitecture}
    />
  );
}

describe("ToursView", () => {
  afterEach(() => {
    cleanup();
  });

  it("renders informative empty state gracefully when tours array is empty", () => {
    const onGoToArchitecture = vi.fn();
    render(
      <ToursHarness tours={[]} onGoToArchitecture={onGoToArchitecture} />,
    );

    expect(screen.getByTestId("tours-empty-state")).toBeInTheDocument();
    expect(
      screen.getByText(/双粒度实现链路剧场已就绪/),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /先前往架构图谱/ }));
    expect(onGoToArchitecture).toHaveBeenCalledTimes(1);
  });

  it("steps through macro overview via Next/Prev buttons and ArrowRight/ArrowLeft keyboard controls", () => {
    render(<ToursHarness />);

    expect(screen.getByText("1. 认领 Spec 并创建隔离 Worktree")).toBeInTheDocument();
    expect(screen.getByTestId("code-spotlight")).toHaveTextContent("WorkflowEngine.tick");

    // Next button
    fireEvent.click(screen.getByRole("button", { name: "下一步" }));
    expect(screen.getByText("2. 独立审查与认识论隔离")).toBeInTheDocument();
    expect(screen.getByTestId("code-spotlight")).toHaveTextContent(
      "ReviewOrchestrator.run_convergent_review",
    );

    // ArrowLeft keyboard back to step 1
    fireEvent.keyDown(window, { key: "ArrowLeft" });
    expect(screen.getByText("1. 认领 Spec 并创建隔离 Worktree")).toBeInTheDocument();

    // ArrowRight keyboard forward to step 2
    fireEvent.keyDown(window, { key: "ArrowRight" });
    expect(screen.getByText("2. 独立审查与认识论隔离")).toBeInTheDocument();
  });

  it("expands and collapses Level 2 deep dives syncing narrative, extra canvas nodes, and source/test spotlight", () => {
    render(<ToursHarness />);

    // Initially at macro level: extra node is NOT on canvas, spotlight shows macro symbol
    expect(screen.queryByTestId("tour-node-node-guard-helper")).not.toBeInTheDocument();
    expect(screen.getByTestId("code-spotlight")).toHaveTextContent("WorkflowEngine.tick");

    // Expand Level 2 deep dive
    fireEvent.click(screen.getByTestId("deep-dive-toggle-dd-path-guard"));

    // 1. Narrative expanded
    expect(screen.getByTestId("deep-dive-body-dd-path-guard")).toHaveTextContent(
      "evaluate_path_boundaries",
    );
    // 2. Canvas dynamically merges extra_nodes
    const extraNode = screen.getByTestId("tour-node-node-guard-helper");
    expect(extraNode).toBeInTheDocument();
    expect(extraNode).toHaveAttribute("data-extra", "true");
    // 3. Source spotlight automatically switches to deep dive's code_refs
    expect(screen.getByTestId("code-spotlight")).toHaveTextContent(
      "evaluate_path_boundaries",
    );

    // Switch Pane 3 from 源码实现 (code_refs) to 验证测试 (test_refs)
    fireEvent.click(screen.getByTestId("spotlight-tab-tests"));
    expect(screen.getByTestId("code-spotlight")).toHaveTextContent(
      "test_path_boundary_blocks_protected",
    );

    // Collapse via Escape keyboard shortcut
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByTestId("deep-dive-body-dd-path-guard")).not.toBeInTheDocument();
    expect(screen.queryByTestId("tour-node-node-guard-helper")).not.toBeInTheDocument();
    // Spotlight reverts cleanly to macro step's test_refs
    expect(screen.getByTestId("code-spotlight")).toHaveTextContent(
      "test_tick_executes_ready_spec",
    );
  });

  it("jumps from clicked canvas node to module in ArchitectureView", () => {
    const onJumpToModule = vi.fn();
    render(<ToursHarness onJumpToModule={onJumpToModule} />);

    fireEvent.click(screen.getByTestId("tour-node-node-workspace"));
    const jumpBar = screen.getByTestId("tour-node-jump-bar");
    expect(jumpBar).toHaveTextContent("forgecruise/workspace.py");

    fireEvent.click(screen.getByRole("button", { name: /在架构图谱中查看 workspace\.py/ }));
    expect(onJumpToModule).toHaveBeenCalledWith("forgecruise/workspace.py");
  });
});
