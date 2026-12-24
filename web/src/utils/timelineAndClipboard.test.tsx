import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ReviewFinding, TimelineStep } from "../api/client";
import { CopyCommand, CopyCommandButton } from "../components/CopyCommand";
import { copyCommandToClipboard, sanitizeCommandText } from "./clipboard";
import {
  buildWaterfallSegments,
  groupTimelineByRound,
  isUnresolvedOrRecurred,
} from "./timeline";

describe("timeline helpers: null-delta, CJK findings, and zero-duration waterfall bars", () => {
  it("preserves null-delta historical and CJK findings without fabricating fixed deltas", () => {
    const findings: ReviewFinding[] = [
      {
        id: "f-hist-1",
        run_id: "run-hist",
        round_num: 0,
        severity: "major",
        category: "correctness",
        file_path: "forgecruise/store.py",
        line: 42,
        title: "历史记录缺少并发锁校验",
        detail: "需要在状态更新前获取文件锁。",
        delta: null,
        disposition: "active",
        disposition_reason: "",
        evidence_trace: "",
      },
      {
        id: "f-hist-2",
        run_id: "run-hist",
        round_num: 1,
        severity: "minor",
        category: "style",
        file_path: "forgecruise/store.py",
        line: 88,
        title: "已修复的历史告警",
        detail: "",
        delta: "fixed",
        disposition: "active",
        disposition_reason: "",
        evidence_trace: "",
      },
    ];

    const groups = groupTimelineByRound([], findings);
    expect(groups).toHaveLength(2);
    expect(groups[0].findings[0].delta).toBeNull();
    expect(groups[0].findings[0].title).toBe("历史记录缺少并发锁校验");
    expect(isUnresolvedOrRecurred(groups[0].findings[0])).toBe(true);
    expect(isUnresolvedOrRecurred(groups[1].findings[0])).toBe(false);
  });

  it("handles zero-duration, empty, and parallel waterfall steps without NaN or >100% overflow", () => {
    // Empty steps + zero fallback stages -> empty array, no NaN
    expect(
      buildWaterfallSegments([], {
        codingMs: 0,
        reviewMs: 0,
        autofixMs: 0,
        verifyMs: 0,
      }),
    ).toEqual([]);

    // Zero-duration completed steps only -> empty array
    const zeroCompleted: TimelineStep[] = [
      {
        id: "s0",
        run_id: "r1",
        round_num: 0,
        kind: "coding",
        status: "passed",
        summary: "Instant",
        duration_ms: 0,
        output_excerpt: "",
        diff_excerpt: "",
        lessons_injected: [],
      },
    ];
    expect(
      buildWaterfallSegments(zeroCompleted, {
        codingMs: 0,
        reviewMs: 0,
        autofixMs: 0,
        verifyMs: 0,
      }),
    ).toEqual([]);

    // Running step with 0ms elapsed -> finite 100%, no NaN
    const zeroRunning: TimelineStep[] = [
      {
        id: "s-run-0",
        run_id: "r1",
        round_num: 0,
        kind: "verify",
        status: "running",
        summary: "Starting verify",
        duration_ms: 0,
        output_excerpt: "",
        diff_excerpt: "",
        lessons_injected: [],
      },
    ];
    const runningSegs = buildWaterfallSegments(zeroRunning, {
      codingMs: 0,
      reviewMs: 0,
      autofixMs: 0,
      verifyMs: 0,
    });
    expect(runningSegs).toHaveLength(1);
    expect(Number.isFinite(runningSegs[0].percent)).toBe(true);
    expect(runningSegs[0].percent).toBeCloseTo(100, 5);

    // Many parallel tiny steps + one large step -> sum is strictly <= 100% (never overflows)
    const manySteps: TimelineStep[] = [
      {
        id: "big",
        run_id: "r1",
        round_num: 0,
        kind: "coding",
        status: "passed",
        summary: "Large coding step",
        duration_ms: 100_000,
        output_excerpt: "",
        diff_excerpt: "",
        lessons_injected: [],
      },
      ...Array.from({ length: 10 }, (_, idx) => ({
        id: `tiny-${idx}`,
        run_id: "r1",
        round_num: 0,
        kind: "verify" as const,
        status: "passed" as const,
        summary: `Parallel check ${idx}`,
        duration_ms: 50,
        output_excerpt: "",
        diff_excerpt: "",
        lessons_injected: [],
      })),
    ];
    const segs = buildWaterfallSegments(manySteps, {
      codingMs: 100_000,
      reviewMs: 0,
      autofixMs: 0,
      verifyMs: 500,
    });
    const totalPct = segs.reduce((sum, s) => sum + s.percent, 0);
    expect(segs.every((s) => Number.isFinite(s.percent) && s.percent > 0)).toBe(
      true,
    );
    expect(totalPct).toBeCloseTo(100, 5);
    expect(totalPct).toBeLessThanOrEqual(100.0001);
  });
});

describe("clipboard helper & CopyCommand safety and honest failure", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("strips CR, LF, and control characters before copying", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    expect(sanitizeCommandText("forgecruise run\r\nrm -rf /\u0007")).toBe(
      "forgecruise run rm -rf /",
    );

    const ok = await copyCommandToClipboard(
      "forgecruise spec approve FEAT-1\nwhoami\r\t",
    );
    expect(ok).toBe(true);
    expect(writeText).toHaveBeenCalledWith(
      "forgecruise spec approve FEAT-1 whoami",
    );
  });

  it("falls back to textarea + execCommand when Clipboard API rejects and restores focus", async () => {
    const writeText = vi.fn().mockRejectedValue(new Error("NotAllowedError"));
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    let copiedTextareaValue = "";
    const execCommand = vi.fn((cmd: string) => {
      if (cmd === "copy") {
        const active = document.activeElement as HTMLTextAreaElement | null;
        copiedTextareaValue = active?.value ?? "";
        return true;
      }
      return false;
    });
    Object.defineProperty(document, "execCommand", {
      value: execCommand,
      configurable: true,
    });

    render(<CopyCommand command={"forgecruise run once\n--spec FEAT-9"} />);
    const button = screen.getByRole("button", { name: /Copy command/i });
    button.focus();
    expect(document.activeElement).toBe(button);

    fireEvent.click(button);

    await waitFor(() => {
      expect(screen.getByText("Copied")).toBeInTheDocument();
    });
    expect(execCommand).toHaveBeenCalledWith("copy");
    expect(copiedTextareaValue).toBe("forgecruise run once --spec FEAT-9");
    expect(document.activeElement).toBe(button);
  });

  it("shows honest Copy failed state when Clipboard API rejects and execCommand returns false", async () => {
    const writeText = vi.fn().mockRejectedValue(new Error("HTTP insecure"));
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    Object.defineProperty(document, "execCommand", {
      value: vi.fn().mockReturnValue(false),
      configurable: true,
    });

    render(
      <CopyCommandButton
        command="forgecruise pr approve FIX-1"
        label="Copy CLI"
      />,
    );

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Copy command/i }));
      await Promise.resolve();
    });

    expect(screen.getByText("Copy failed")).toBeInTheDocument();
    expect(screen.queryByText("Copied")).not.toBeInTheDocument();
  });
});
