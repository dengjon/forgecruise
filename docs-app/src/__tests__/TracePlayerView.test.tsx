import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TracePlayerView } from "../views/TracePlayerView";
import { loadRealExplorerData } from "./realDataHelper";

function RealTraceHarness({
  initialTrace = "",
  onJumpToTour = vi.fn(),
  onJumpToModule = vi.fn(),
}: {
  initialTrace?: string;
  onJumpToTour?: (tourId: string) => void;
  onJumpToModule?: (modulePath: string, symbolName?: string) => void;
}) {
  const data = loadRealExplorerData();
  const [traceId, setTraceId] = useState(initialTrace);
  const [cursor, setCursor] = useState<number | null>(null);

  return (
    <TracePlayerView
      traces={data.traces}
      tours={data.tours}
      selectedTraceId={traceId}
      cursor={cursor}
      onSelectTrace={(id) => {
        setTraceId(id);
        setCursor(null);
      }}
      onCursorChange={setCursor}
      onJumpToTour={onJumpToTour}
      onJumpToModule={onJumpToModule}
    />
  );
}

describe("TracePlayerView (real extracted Golden Traces)", () => {
  afterEach(() => {
    cleanup();
  });

  it("enforces real LES-001 coding/autofix vs [] review epistemic contrast in extracted trace-review-convergence-poc", () => {
    const data = loadRealExplorerData();

    // Every review step across all 4 traces must strictly have lessons_injected == []
    for (const trace of data.traces) {
      for (const step of trace.timeline_steps) {
        if (step.kind === "review") {
          expect(step.lessons_injected).toEqual([]);
        }
      }
    }

    const trace2 = data.traces.find(
      (t) => t.id === "trace-review-convergence-poc",
    );
    expect(trace2).toBeDefined();
    const codingOrAutofix = trace2!.timeline_steps.filter(
      (s) => s.kind === "coding" || s.kind === "autofix",
    );
    expect(codingOrAutofix.length).toBeGreaterThanOrEqual(2);
    expect(
      codingOrAutofix.every(
        (s) => s.lessons_injected.includes("LES-001"),
      ),
    ).toBe(true);
  });

  it("switches across all 4 real recorded Golden Traces and verifies epistemic isolation + funnel", () => {
    render(<RealTraceHarness />);

    // Trace 1: zero-touch lifecycle with LES-001 on coding and [] on review
    expect(screen.getByTestId("trace-player-view")).toBeInTheDocument();
    expect(
      screen.getByTestId("trace-selector-trace-zero-touch-lifecycle"),
    ).toHaveAttribute("aria-selected", "true");
    const proof1 = screen.getByTestId("trace-epistemic-proof");
    expect(proof1).toHaveTextContent("[LES-001]");
    expect(proof1).toHaveTextContent("lessons_injected: []");
    expect(proof1).toHaveTextContent("PASS · Review 0 Lessons");
    expect(proof1).toHaveTextContent("物理隔离墙");

    // Trace 2: review convergence + PoC sandbox confirmation & Skeptic refutation + LES-001 epistemic contrast
    fireEvent.click(
      screen.getByTestId("trace-selector-trace-review-convergence-poc"),
    );
    const proof2 = screen.getByTestId("trace-epistemic-proof");
    expect(proof2).toHaveTextContent("[LES-001]");
    expect(proof2).toHaveTextContent("lessons_injected: []");

    // ReviewFunnelDiagram renders above the fold with all 5 stages
    const funnel = screen.getByTestId("review-funnel-diagram");
    expect(funnel).toHaveTextContent("Round 0 发现");
    expect(funnel).toHaveTextContent("Skeptic Verifier");
    expect(funnel).toHaveTextContent("临时沙箱 PoC 门控");
    expect(funnel).toHaveTextContent("Round 1 Auto-Fix");
    expect(funnel).toHaveTextContent("[LES-001]");
    expect(funnel).toHaveTextContent("Round 1 复审");

    // Clicking the PoC stage jumps cursor to review.poc_verified, highlights the finding, and expands PoC excerpt
    fireEvent.click(screen.getByTestId("funnel-stage-funnel-poc-gate"));
    expect(screen.getByTestId("trace-cursor-badge")).toHaveTextContent(
      "事件 4 / 11",
    );
    const convergence = screen.getByTestId("trace-review-convergence");
    expect(convergence).toHaveTextContent("refuted_by_verifier");
    expect(convergence).toHaveTextContent("confirmed_by_poc");
    expect(convergence).toHaveTextContent("poc: confirmed");
    expect(convergence).toHaveTextContent("assert -1 == 5");
    expect(
      screen.getByTestId("trace-finding-trace-review-convergence-poc-finding-2"),
    ).toHaveAttribute("data-highlighted", "true");

    // Trace 3: concurrent merge queue with real path_overlap_policy=defer interval & Live HUD
    fireEvent.click(
      screen.getByTestId("trace-selector-trace-concurrent-merge-queue"),
    );
    expect(screen.getByTestId("swimlane-row-FIX-001")).toBeInTheDocument();
    expect(screen.getByTestId("swimlane-row-FIX-002")).toBeInTheDocument();
    expect(screen.getByTestId("swimlane-row-FIX-003")).toBeInTheDocument();
    expect(screen.getByTestId("swimlane-defer-bar-FIX-002")).toBeInTheDocument();
    expect(screen.getByTestId("trace-wal-ledger")).toHaveTextContent(
      "scheduler.deferred",
    );

    // Live Frame HUD starts on scheduler.deferred (2 / 2 occupied + defer lock badge)
    expect(screen.getByTestId("hud-slot-occupancy")).toHaveTextContent(
      "2 / 2 占满",
    );
    expect(screen.getByTestId("hud-lock-indicators")).toHaveTextContent(
      "path_overlap_policy: defer (FIX-002 避让 FIX-001)",
    );

    // Clicking Trial-Merge bookmark updates cursor and HUD lock badges
    fireEvent.click(screen.getByTestId("trace-bookmark-bm-reverify"));
    expect(screen.getByTestId("hud-lock-indicators")).toHaveTextContent(
      "GitRepoLocks.merge_branch 串行合入",
    );
    expect(screen.getByTestId("hud-lock-indicators")).toHaveTextContent(
      "merge_freshness: trial_merge_verify",
    );

    // Trace 4: all 4 real Needs You gates with exact suggested_cli commands
    fireEvent.click(screen.getByTestId("trace-selector-trace-human-gates"));
    const gatesBar = screen.getByTestId("trace-gates-action-bar");
    expect(gatesBar).toHaveTextContent("forgecruise spec approve FEAT-001");
    expect(gatesBar).toHaveTextContent("forgecruise run retry FIX-001");
    expect(gatesBar).toHaveTextContent("forgecruise run retry FIX-002");
    expect(gatesBar).toHaveTextContent("forgecruise pr approve FIX-003");
    // Live HUD shows Needs You gate lock on initial high-signal cursor
    expect(screen.getByTestId("hud-lock-indicators")).toHaveTextContent(
      "Needs You 门控拦截",
    );
    // Multi-round finding recurrence badge
    expect(screen.getByTestId("trace-review-convergence")).toHaveTextContent(
      "recurred",
    );
  });

  it("starts at the first high-signal turning point, supports bookmarks, time-axis/tooltips, and scrubs SQLite WAL events", () => {
    const onJumpToTour = vi.fn();
    const onJumpToModule = vi.fn();
    render(
      <RealTraceHarness
        initialTrace="trace-review-convergence-poc"
        onJumpToTour={onJumpToTour}
        onJumpToModule={onJumpToModule}
      />,
    );

    // Smart non-terminal initial cursor lands at turning point #1 (review.skeptic_verified: 事件 3 / 11)
    expect(screen.getByTestId("trace-cursor-badge")).toHaveTextContent(
      "事件 3 / 11",
    );
    expect(screen.getByTestId("hud-focused-event")).toHaveTextContent(
      "review.skeptic_verified",
    );
    expect(screen.getByTestId("trace-time-axis")).toHaveTextContent("0ms");
    expect(screen.getByTestId("trace-playhead-marker")).toBeInTheDocument();

    // Hovering a narrow path_check step reveals rich accessible tooltip without garbled truncation
    const pathCheckStep = screen.getByTestId(
      "swimlane-step-trace-review-convergence-poc-step-2",
    );
    expect(pathCheckStep.textContent).not.toContain("...");
    fireEvent.mouseEnter(pathCheckStep);
    const tooltip = screen.getByTestId(
      "step-tooltip-trace-review-convergence-poc-step-2",
    );
    expect(tooltip).toHaveTextContent("Path Guard");
    expect(tooltip).toHaveTextContent("42ms – 50ms");
    fireEvent.mouseLeave(pathCheckStep);

    // Bookmark jump to Auto-Fix round 1
    fireEvent.click(screen.getByTestId("trace-bookmark-bm-autofix"));
    expect(screen.getByTestId("trace-cursor-badge")).toHaveTextContent(
      "事件 5 / 11",
    );
    expect(screen.getByTestId("hud-lock-indicators")).toHaveTextContent(
      "Bounded Auto-Fix",
    );

    // Reset to first event
    fireEvent.click(screen.getByTestId("trace-reset"));
    expect(screen.getByTestId("trace-cursor-badge")).toHaveTextContent(
      "事件 1 / 11",
    );
    expect(screen.getByTestId("wal-event-1")).toBeInTheDocument();
    expect(screen.queryByTestId("wal-event-2")).not.toBeInTheDocument();

    // Step forward twice
    fireEvent.click(screen.getByTestId("trace-step-next"));
    fireEvent.click(screen.getByTestId("trace-step-next"));
    expect(screen.getByTestId("trace-cursor-badge")).toHaveTextContent(
      "事件 3 / 11",
    );
    expect(screen.getByTestId("wal-event-3")).toHaveTextContent(
      "review.skeptic_verified",
    );

    // Step back once
    fireEvent.click(screen.getByTestId("trace-step-prev"));
    expect(screen.getByTestId("trace-cursor-badge")).toHaveTextContent(
      "事件 2 / 11",
    );

    // Scrub via range input to index 3 (4th event: review.poc_verified)
    fireEvent.change(screen.getByTestId("trace-scrubber"), {
      target: { value: "3" },
    });
    expect(screen.getByTestId("trace-cursor-badge")).toHaveTextContent(
      "事件 4 / 11",
    );
    expect(screen.getByTestId("wal-event-4")).toHaveTextContent(
      "review.poc_verified",
    );

    // Speed toggle
    fireEvent.click(screen.getByTestId("trace-speed-2x"));

    // Jump to matching Tour & source module
    fireEvent.click(screen.getByTestId("trace-jump-tour-tour-02-review-poc"));
    expect(onJumpToTour).toHaveBeenCalledWith("tour-02-review-poc");

    fireEvent.click(
      screen.getAllByTestId("trace-jump-module-forgecruise/review.py")[0],
    );
    expect(onJumpToModule).toHaveBeenCalledWith(
      "forgecruise/review.py",
      "ReviewOrchestrator",
    );
  });
});
