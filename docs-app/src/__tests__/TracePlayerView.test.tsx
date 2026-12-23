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

  it("switches across all 4 real recorded Golden Traces and verifies epistemic isolation", () => {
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

    // Trace 2: review convergence + PoC sandbox confirmation & Skeptic refutation
    fireEvent.click(
      screen.getByTestId("trace-selector-trace-review-convergence-poc"),
    );
    const convergence = screen.getByTestId("trace-review-convergence");
    expect(convergence).toHaveTextContent("refuted_by_verifier");
    expect(convergence).toHaveTextContent("confirmed_by_poc");
    expect(convergence).toHaveTextContent("poc: confirmed");

    // Expand PoC excerpt and verify real assertion failure output
    const pocToggle = screen.getByRole("button", {
      name: /查看临时沙箱 PoC 复现摘录/,
    });
    fireEvent.click(pocToggle);
    expect(convergence).toHaveTextContent("assert -1 == 5");

    // Trace 3: concurrent merge queue with real path_overlap_policy=defer interval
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

    // Trace 4: all 4 real Needs You gates with exact suggested_cli commands
    fireEvent.click(screen.getByTestId("trace-selector-trace-human-gates"));
    const gatesBar = screen.getByTestId("trace-gates-action-bar");
    expect(gatesBar).toHaveTextContent("forgecruise spec approve FEAT-001");
    expect(gatesBar).toHaveTextContent("forgecruise run retry FIX-001");
    expect(gatesBar).toHaveTextContent("forgecruise run retry FIX-002");
    expect(gatesBar).toHaveTextContent("forgecruise pr approve FIX-003");
    // Multi-round finding recurrence badge
    expect(screen.getByTestId("trace-review-convergence")).toHaveTextContent(
      "recurred",
    );
  });

  it("scrubs monotonic SQLite WAL events via Reset, Next/Prev, Range Scrubber, and jumps cleanly to tours & modules", () => {
    const onJumpToTour = vi.fn();
    const onJumpToModule = vi.fn();
    render(
      <RealTraceHarness
        initialTrace="trace-review-convergence-poc"
        onJumpToTour={onJumpToTour}
        onJumpToModule={onJumpToModule}
      />,
    );

    // Default cursor lands at the end (11 / 11)
    expect(screen.getByTestId("trace-cursor-badge")).toHaveTextContent(
      "事件 11 / 11",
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
