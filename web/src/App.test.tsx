import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
import type { ReviewFinding, TimelineStep } from "./api/client";
import {
  buildWaterfallSegments,
  groupTimelineByRound,
  isUnresolvedOrRecurred,
} from "./utils/timeline";
import {
  computeElapsedMs,
  formatDurationMs,
  formatMeasuredDurationMs,
  formatRelativeTime,
  isSafeHttpUrl,
} from "./utils/format";
import { countChecklistItems, MarkdownContent } from "./utils/markdown";
import { buildSearchFromState, parseUrlState } from "./utils/urlState";

const MOCK_OVERVIEW = {
  project_name: "forgecruise-demo",
  default_branch: "main",
  protected_branches: ["main", "master", "release/*"],
  protected_paths: ["tests/", ".github/", ".forgecruise/"],
  runner: "mock",
  host: "local",
  max_concurrent_runs: 2,
  max_autofix_rounds: 2,
  counts_by_status: {
    draft: 1,
    review_required: 1,
    ready: 2,
    active: 1,
    needs_human: 1,
    merged: 1,
    closed: 1,
  },
  needs_you_count: 2,
  active_runs_count: 1,
  active_lessons_count: 1,
  latest_event_id: 6,
  allowed_paths_mode: "advisory",
  test_integrity_mode: "audit",
};

const MOCK_SPEC_DETAILS: Record<string, string> = {
  "REFACTOR-001":
    "## Goal\nOptimize **SQLite WAL** timeline queries using `PRAGMA wal_checkpoint`.\n\n### Acceptance\n- [x] Verify index usage\n- [ ] Benchmark query latency\n\nSee [Reference Docs](https://example.com/wal) and [Unsafe Link](javascript:alert(1)).\n\n```sql\nSELECT * FROM runs ORDER BY started_at DESC;\n```\n",
  "FEAT-001": "## Goal\nDisplay stage percentiles.\n\n1. Compute P50\n2. Compute P95\n",
  "FEAT-002": "## Goal\nAdd SSE connection status indicator.\n",
  "FEAT-003": "## Goal\nBuild active streaming telemetry worker.\n",
  "FEAT-004": "## Goal\nIntegrate blocked downstream UI panel.\n",
  "DRAFT-001": "## Goal\nExploratory draft contract.\n",
  "MERGED-001": "## Goal\nAlready landed on default branch.\n",
  "CLOSED-001": "## Goal\nSuperseded contract.\n",
};

const MOCK_SPECS_SUMMARY = [
  {
    id: "REFACTOR-001",
    slug: "streamline-wal",
    title: "Streamline SQLite WAL timeline queries",
    kind: "refactor",
    status: "needs_human",
    target_branch: "main",
    depends_on: [],
    owner: "alice",
    reviewers: ["bob", "carol"],
    dispatch_mode: "shared",
    spec_review: false,
    spec_approved: false,
    allowed_paths: ["app/store/"],
    authorized_protected_paths: [],
    verify_cmd: null,
    body_markdown: "",
    file_path: "specs/active/REFACTOR-001-streamline-wal/spec.md",
    archived: false,
    dependents: ["FEAT-001"],
    unmet_dependencies: [],
    active_gate: "awaiting_pr_approval",
    gate_reason: "Protected branch 'main' requires human PR approval.",
    suggested_cli: "forgecruise pr approve REFACTOR-001",
    latest_run_id: "run-001",
    latest_run_phase: "needs_human",
    latest_run_started_at: "2026-12-21T08:00:00Z",
    runs_count: 2,
    autofix_round: 1,
    pr_number: 2,
    pr_url: "https://github.com/org/repo/pull/2",
    landed_on_default_branch: false,
  },
  {
    id: "FEAT-001",
    slug: "latency-cards",
    title: "Surface P50 and P95 stage latency cards",
    kind: "feat",
    status: "review_required",
    target_branch: "main",
    depends_on: ["REFACTOR-001"],
    owner: "bob",
    reviewers: ["alice"],
    dispatch_mode: "any",
    spec_review: true,
    spec_approved: false,
    allowed_paths: ["web/src/"],
    authorized_protected_paths: [],
    verify_cmd: null,
    body_markdown: "",
    file_path: "specs/active/FEAT-001-latency-cards/spec.md",
    archived: false,
    dependents: [],
    unmet_dependencies: ["REFACTOR-001"],
    active_gate: "spec_review_required",
    gate_reason: "Spec contract requires human approval before autonomous dispatch.",
    suggested_cli: "forgecruise spec approve FEAT-001",
    latest_run_id: null,
    latest_run_phase: null,
    latest_run_started_at: null,
    runs_count: 0,
    autofix_round: 0,
    pr_number: null,
    pr_url: null,
    landed_on_default_branch: false,
  },
  {
    id: "FEAT-002",
    slug: "runnable-ready-item",
    title: "Add runnable ready worker metrics",
    kind: "feat",
    status: "ready",
    target_branch: "main",
    depends_on: ["MERGED-001"],
    owner: "alice",
    reviewers: [],
    dispatch_mode: "local",
    spec_review: false,
    spec_approved: true,
    allowed_paths: ["forgecruise/metrics/"],
    authorized_protected_paths: [],
    verify_cmd: null,
    body_markdown: "",
    file_path: "specs/active/FEAT-002-runnable-ready-item/spec.md",
    archived: false,
    dependents: [],
    unmet_dependencies: [],
    active_gate: null,
    gate_reason: "",
    suggested_cli: "forgecruise run once --spec FEAT-002",
    latest_run_id: null,
    latest_run_phase: null,
    latest_run_started_at: null,
    runs_count: 0,
    autofix_round: 0,
    pr_number: null,
    pr_url: null,
    landed_on_default_branch: false,
  },
  {
    id: "FEAT-003",
    slug: "active-live-item",
    title: "Stream live phase telemetry updates",
    kind: "perf",
    status: "active",
    target_branch: "main",
    depends_on: [],
    owner: "carol",
    reviewers: ["alice"],
    dispatch_mode: "shared",
    spec_review: false,
    spec_approved: true,
    allowed_paths: ["forgecruise/api/"],
    authorized_protected_paths: [],
    verify_cmd: null,
    body_markdown: "",
    file_path: "specs/active/FEAT-003-active-live-item/spec.md",
    archived: false,
    dependents: ["FEAT-004"],
    unmet_dependencies: [],
    active_gate: null,
    gate_reason: "",
    suggested_cli: null,
    latest_run_id: "run-live-003",
    latest_run_phase: "verifying",
    latest_run_started_at: new Date(Date.now() - 45_000).toISOString(),
    runs_count: 1,
    autofix_round: 1,
    pr_number: 18,
    pr_url: "https://github.com/org/repo/pull/18",
    landed_on_default_branch: false,
  },
  {
    id: "FEAT-004",
    slug: "blocked-ready-item",
    title: "Render downstream telemetry alert panel",
    kind: "feat",
    status: "ready",
    target_branch: "main",
    depends_on: ["FEAT-003"],
    owner: "carol",
    reviewers: [],
    dispatch_mode: "any",
    spec_review: false,
    spec_approved: true,
    allowed_paths: ["web/src/"],
    authorized_protected_paths: [],
    verify_cmd: null,
    body_markdown: "",
    file_path: "specs/active/FEAT-004-blocked-ready-item/spec.md",
    archived: false,
    dependents: [],
    unmet_dependencies: ["FEAT-003"],
    active_gate: null,
    gate_reason: "",
    suggested_cli: null,
    latest_run_id: null,
    latest_run_phase: null,
    latest_run_started_at: null,
    runs_count: 0,
    autofix_round: 0,
    pr_number: null,
    pr_url: null,
    landed_on_default_branch: false,
  },
  {
    id: "DRAFT-001",
    slug: "draft-backlog-idea",
    title: "Draft exploration for queue prioritization",
    kind: "feat",
    status: "draft",
    target_branch: "main",
    depends_on: [],
    owner: "bob",
    reviewers: [],
    dispatch_mode: "any",
    spec_review: true,
    spec_approved: false,
    allowed_paths: ["docs/"],
    authorized_protected_paths: [],
    verify_cmd: null,
    body_markdown: "",
    file_path: "specs/active/DRAFT-001-draft-backlog-idea/spec.md",
    archived: false,
    dependents: [],
    unmet_dependencies: [],
    active_gate: null,
    gate_reason: "",
    suggested_cli: null,
    latest_run_id: null,
    latest_run_phase: null,
    latest_run_started_at: null,
    runs_count: 0,
    autofix_round: 0,
    pr_number: null,
    pr_url: null,
    landed_on_default_branch: false,
  },
  {
    id: "MERGED-001",
    slug: "landed-baseline",
    title: "Landed baseline schema contract",
    kind: "fix",
    status: "merged",
    target_branch: "main",
    depends_on: [],
    owner: "alice",
    reviewers: [],
    dispatch_mode: "any",
    spec_review: false,
    spec_approved: true,
    allowed_paths: ["app/"],
    authorized_protected_paths: [],
    verify_cmd: null,
    body_markdown: "",
    file_path: "specs/archive/MERGED-001-landed-baseline/spec.md",
    archived: true,
    dependents: ["FEAT-002"],
    unmet_dependencies: [],
    active_gate: null,
    gate_reason: "",
    suggested_cli: null,
    latest_run_id: null,
    latest_run_phase: null,
    latest_run_started_at: null,
    runs_count: 1,
    autofix_round: 0,
    pr_number: 1,
    pr_url: "local://pr/1",
    landed_on_default_branch: true,
  },
  {
    id: "CLOSED-001",
    slug: "retired-spike",
    title: "Closed exploratory spike",
    kind: "refactor",
    status: "closed",
    target_branch: "main",
    depends_on: [],
    owner: "bob",
    reviewers: [],
    dispatch_mode: "any",
    spec_review: false,
    spec_approved: false,
    allowed_paths: [],
    authorized_protected_paths: [],
    verify_cmd: null,
    body_markdown: "",
    file_path: "specs/archive/CLOSED-001-retired-spike/spec.md",
    archived: true,
    dependents: [],
    unmet_dependencies: [],
    active_gate: null,
    gate_reason: "",
    suggested_cli: null,
    latest_run_id: null,
    latest_run_phase: null,
    latest_run_started_at: null,
    runs_count: 0,
    autofix_round: 0,
    pr_number: null,
    pr_url: null,
    landed_on_default_branch: false,
  },
];

const MOCK_RUNS = [
  {
    id: "run-live-003",
    spec_id: "FEAT-003",
    phase: "verifying",
    branch_name: "fc/FEAT-003-active-live-item",
    target_branch: "main",
    worktree_path: null,
    base_sha: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    head_sha: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    autofix_round: 1,
    max_autofix_rounds: 2,
    pr_number: 18,
    pr_url: "https://github.com/org/repo/pull/18",
    pr_approved: false,
    merge_sha: null,
    needs_human_gate: null,
    status_reason: "Running verification command",
    suggested_cli: null,
    lessons_used: ["LES-001"],
    changed_files: ["forgecruise/api/app.py"],
    coding_ms: 15000,
    review_ms: 9000,
    autofix_ms: 5000,
    verify_ms: 0,
    stage: "full",
    started_at: new Date(Date.now() - 45_000).toISOString(),
    updated_at: new Date().toISOString(),
    finished_at: null,
  },
  {
    id: "run-001",
    spec_id: "REFACTOR-001",
    phase: "needs_human",
    branch_name: "fc/REFACTOR-001-streamline-wal",
    target_branch: "main",
    worktree_path: null,
    base_sha: "1111111111111111111111111111111111111111",
    head_sha: "2222222222222222222222222222222222222222",
    autofix_round: 1,
    max_autofix_rounds: 2,
    pr_number: 2,
    pr_url: "https://github.com/org/repo/pull/2",
    pr_approved: false,
    merge_sha: null,
    needs_human_gate: "awaiting_pr_approval",
    status_reason: "Protected branch 'main' requires human PR approval.",
    suggested_cli: "forgecruise pr approve REFACTOR-001",
    lessons_used: ["LES-001"],
    changed_files: ["app/core.py"],
    coding_ms: 12000,
    review_ms: 8500,
    autofix_ms: 6500,
    verify_ms: 21000,
    stage: "full",
    started_at: "2026-12-21T08:00:00Z",
    updated_at: "2026-12-21T08:01:00Z",
    finished_at: null,
  },
  {
    id: "run-000",
    spec_id: "REFACTOR-001",
    phase: "aborted",
    branch_name: "fc/REFACTOR-001-streamline-wal",
    target_branch: "main",
    worktree_path: null,
    base_sha: "1111111111111111111111111111111111111111",
    head_sha: "1111111111111111111111111111111111111111",
    autofix_round: 0,
    max_autofix_rounds: 2,
    pr_number: null,
    pr_url: null,
    pr_approved: false,
    merge_sha: null,
    needs_human_gate: null,
    status_reason: "Previous attempt superseded.",
    suggested_cli: null,
    lessons_used: [],
    changed_files: [],
    coding_ms: 18000,
    review_ms: 0,
    autofix_ms: 0,
    verify_ms: 0,
    stage: "full",
    started_at: "2026-12-20T08:00:00Z",
    updated_at: "2026-12-20T08:01:00Z",
    finished_at: "2026-12-20T08:01:00Z",
  },
];

const MOCK_RUN_DETAILS: Record<string, unknown> = {
  "run-001": {
    ...MOCK_RUNS[1],
    steps: [
      {
        id: "step-1",
        run_id: "run-001",
        round_num: 0,
        kind: "coding",
        status: "passed",
        summary: "Applied initial worktree changes",
        duration_ms: 12000,
        output_excerpt: "Updated app/core.py",
        diff_excerpt: "",
        lessons_injected: ["LES-001"],
        started_at: "2026-12-21T08:00:00Z",
        finished_at: "2026-12-21T08:00:10Z",
      },
      {
        id: "step-2",
        run_id: "run-001",
        round_num: 0,
        kind: "review",
        status: "passed",
        summary: "Independent review passed with 0 blocking findings.",
        duration_ms: 8500,
        output_excerpt: "",
        diff_excerpt: "",
        lessons_injected: [],
        started_at: "2026-12-21T08:00:11Z",
        finished_at: "2026-12-21T08:00:20Z",
      },
    ],
    findings: [
      {
        id: "find-1",
        run_id: "run-001",
        round_num: 0,
        severity: "minor",
        category: "clarity",
        file_path: "app/core.py",
        line: 12,
        title: "Consider extracting SQL constant",
        detail: "Non-blocking readability note.",
      },
    ],
  },
  "run-live-003": {
    ...MOCK_RUNS[0],
    steps: [
      {
        id: "step-live-1",
        run_id: "run-live-003",
        round_num: 0,
        kind: "coding",
        status: "passed",
        summary: "Implemented live telemetry handler",
        duration_ms: 15000,
        output_excerpt: "",
        diff_excerpt: "",
        lessons_injected: ["LES-001"],
        started_at: new Date(Date.now() - 45_000).toISOString(),
        finished_at: new Date(Date.now() - 30_000).toISOString(),
      },
    ],
    findings: [],
  },
};

const MOCK_HARNESS = {
  telemetry: {
    total_runs: 3,
    merged_runs: 2,
    needs_human_runs: 1,
    aborted_runs: 0,
    first_pass_review_rate: 0.6667,
    avg_autofix_rounds: 0.5,
    human_intervention_rate: 0.3333,
    coding_latency: { p50_ms: 120, p95_ms: 180 },
    review_latency: { p50_ms: 85, p95_ms: 110 },
    autofix_latency: { p50_ms: 65, p95_ms: 65 },
    verify_latency: { p50_ms: 210, p95_ms: 340 },
  },
  clusters: [
    {
      cluster_key: "gate:path_boundary_violation",
      category: "boundary",
      count: 1,
      affected_specs: ["REFACTOR-001"],
      sample_reason:
        "Touched protected_paths without authorization: tests/test_core.py",
    },
  ],
  suggestions: [
    {
      id: "SUG-001",
      category: "lessons",
      severity: "medium",
      title: "Activate pending candidate lesson",
      evidence: "LES-002 distilled from Auto-Fix round.",
      action_hint: "Inspect specs/lessons/LES-002.yaml and activate if valid.",
      cli_command: "forgecruise lesson activate LES-002",
      resolved: false,
    },
    {
      id: "SUG-002",
      category: "verify",
      severity: "low",
      title: "Resolved advisory item",
      evidence: "Already fixed in mainline.",
      action_hint: "No action needed.",
      cli_command: "forgecruise harness report",
      resolved: true,
    },
  ],
  lessons: [
    {
      id: "LES-001",
      title: "Keep FastAPI routes strictly read-only",
      status: "active",
      applies_to_kinds: ["feat", "fix", "refactor", "perf"],
      path_globs: ["forgecruise/api/**"],
      cue: "Modifying API endpoints",
      guidance: "Register GET and SSE endpoints only.",
      counterexample: "Mutation routes introduce dual-write drift.",
      source_run_id: null,
      created_at: "2026-12-21T00:00:00Z",
    },
    {
      id: "LES-002",
      title: "Guard cursor parsing against non-digit inputs",
      status: "candidate",
      applies_to_kinds: ["fix"],
      path_globs: ["app/**"],
      cue: "Parsing SSE cursor strings",
      guidance: "Check raw.isdigit() before int().",
      counterexample: "Unchecked int(raw) raises ValueError.",
      source_run_id: "run-001",
      created_at: "2026-12-21T01:00:00Z",
    },
  ],
};

function createStandardFetchMock() {
  return vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://localhost");
    let payload: unknown = {};

    if (url.pathname === "/api/projects") {
      payload = [];
    } else if (url.pathname === "/api/overview") {
      payload = MOCK_OVERVIEW;
    } else if (url.pathname === "/api/specs") {
      payload = MOCK_SPECS_SUMMARY;
    } else if (url.pathname.startsWith("/api/specs/")) {
      const specId = decodeURIComponent(
        url.pathname.slice("/api/specs/".length),
      );
      const base = MOCK_SPECS_SUMMARY.find((s) => s.id === specId);
      payload = base
        ? { ...base, body_markdown: MOCK_SPEC_DETAILS[specId] ?? "" }
        : {};
    } else if (url.pathname.startsWith("/api/runs/")) {
      const runId = decodeURIComponent(url.pathname.slice("/api/runs/".length));
      payload = MOCK_RUN_DETAILS[runId] ?? MOCK_RUN_DETAILS["run-001"];
    } else if (url.pathname === "/api/runs") {
      payload = MOCK_RUNS;
    } else if (url.pathname === "/api/harness") {
      payload = MOCK_HARNESS;
    }

    return {
      ok: true,
      status: 200,
      json: async () => payload,
    } as Response;
  });
}

describe("Shared Frontend Utilities", () => {
  it("formats durations, relative times, elapsed ms, and validates safe HTTP URLs", () => {
    expect(formatDurationMs(0)).toBe("0s");
    expect(formatDurationMs(420)).toBe("420ms");
    expect(formatDurationMs(18_000)).toBe("18s");
    expect(formatDurationMs((14 * 60 + 2) * 1000)).toBe("14m 02s");
    expect(formatDurationMs(65 * 60 * 1000)).toBe("1h 05m");

    expect(formatMeasuredDurationMs(0, 0)).toBe("Unmeasured");
    expect(formatMeasuredDurationMs(15_000, 0)).toBe("Unmeasured");
    expect(formatMeasuredDurationMs(0, false)).toBe("Unmeasured");
    expect(formatMeasuredDurationMs(null, 2)).toBe("Unmeasured");
    expect(formatMeasuredDurationMs(0, 1)).toBe("0ms");
    expect(formatMeasuredDurationMs(95_000, 2)).toBe("1m 35s");
    expect(formatMeasuredDurationMs(420, true)).toBe("420ms");

    const baseNow = Date.parse("2026-12-21T12:00:00Z");
    expect(formatRelativeTime("2026-12-21T11:59:58Z", baseNow)).toBe("just now");
    expect(formatRelativeTime("2026-12-21T11:59:30Z", baseNow)).toBe("30s ago");
    expect(formatRelativeTime("2026-12-21T11:45:00Z", baseNow)).toBe("15m ago");
    expect(formatRelativeTime("2026-12-21T09:00:00Z", baseNow)).toBe("3h ago");
    expect(formatRelativeTime("2026-12-19T12:00:00Z", baseNow)).toBe("2d ago");
    expect(computeElapsedMs("2026-12-21T11:58:00Z", baseNow)).toBe(120_000);

    expect(isSafeHttpUrl("https://github.com/org/repo/pull/1")).toBe(true);
    expect(isSafeHttpUrl("http://localhost:8787")).toBe(true);
    expect(isSafeHttpUrl("javascript:alert(1)")).toBe(false);
    expect(isSafeHttpUrl("local://pr/2")).toBe(false);
  });

  it("parses and serializes URL navigation and filter states cleanly", () => {
    const parsed = parseUrlState(
      "?tab=specs&project=alpha&owner=alice&partition=active&view=stacks&status=runnable&branch=feat/collab&kind=promote&q=wal&spec=FEAT-001&run=run-001",
    );
    expect(parsed).toEqual({
      tab: "specs",
      project: "alpha",
      owner: "alice",
      partition: "active",
      view: "stacks",
      status: "runnable",
      branch: "feat/collab",
      kind: "promote",
      q: "wal",
      spec: "FEAT-001",
      run: "run-001",
    });

    const serialized = buildSearchFromState(parsed);
    expect(parseUrlState(serialized)).toEqual(parsed);
  });

  it("renders safe Markdown elements with checklist progress and strips unsafe links", () => {
    const md =
      "# Title\n## Section\n- [x] Done task\n- [ ] Pending task\n\nSee [Safe](https://example.com) and [Bad](javascript:alert(1)).\n";
    expect(countChecklistItems(md)).toEqual({ total: 2, checked: 1 });

    render(<MarkdownContent markdown={md} />);
    expect(screen.getByText("1/2 completed")).toBeInTheDocument();
    const safeLink = screen.getByRole("link", { name: "Safe" });
    expect(safeLink).toHaveAttribute("href", "https://example.com");
    expect(screen.queryByRole("link", { name: "Bad" })).not.toBeInTheDocument();
    expect(screen.getByText("Bad")).toBeInTheDocument();
  });

  it("groups timeline rounds, preserves multiple coding attempts, separates micro-steps, and renders backend finding deltas", () => {
    const baseNow = Date.parse("2026-12-21T12:05:00Z");
    const steps: TimelineStep[] = [
      {
        id: "s-r0-code-timeout",
        run_id: "run-conv",
        round_num: 0,
        kind: "coding",
        status: "failed",
        summary: "Timed out after partial worktree progress",
        duration_ms: 180_000,
        output_excerpt: "partial checkpoint saved",
        diff_excerpt: "",
        lessons_injected: ["LES-001"],
        started_at: "2026-12-21T12:00:00Z",
        finished_at: "2026-12-21T12:03:00Z",
      },
      {
        id: "s-r0-code-cont",
        run_id: "run-conv",
        round_num: 0,
        kind: "coding",
        status: "passed",
        summary: "Progress-aware continuation completed patch",
        duration_ms: 45_000,
        output_excerpt: "",
        diff_excerpt: "",
        lessons_injected: ["LES-001"],
        started_at: "2026-12-21T12:03:00Z",
        finished_at: "2026-12-21T12:03:45Z",
      },
      {
        id: "s-r0-path",
        run_id: "run-conv",
        round_num: 0,
        kind: "path_check",
        status: "passed",
        summary: "Allowed paths verified",
        duration_ms: 120,
        output_excerpt: "",
        diff_excerpt: "",
        lessons_injected: [],
      },
      {
        id: "s-r0-pr",
        run_id: "run-conv",
        round_num: 0,
        kind: "pr_sync",
        status: "passed",
        summary: "Synced PR #42",
        duration_ms: 850,
        output_excerpt: "",
        diff_excerpt: "",
        lessons_injected: [],
      },
      {
        id: "s-r0-review",
        run_id: "run-conv",
        round_num: 0,
        kind: "review",
        status: "failed",
        summary: "3 active findings reported",
        duration_ms: 14_000,
        output_excerpt: "",
        diff_excerpt: "",
        lessons_injected: [],
      },
      {
        id: "s-r1-autofix",
        run_id: "run-conv",
        round_num: 1,
        kind: "autofix",
        status: "passed",
        summary: "Applied autofix round 1",
        duration_ms: 25_000,
        output_excerpt: "",
        diff_excerpt: "",
        lessons_injected: ["LES-001"],
      },
      {
        id: "s-r1-review",
        run_id: "run-conv",
        round_num: 1,
        kind: "review",
        status: "failed",
        summary: "Remaining issues after autofix",
        duration_ms: 11_000,
        output_excerpt: "",
        diff_excerpt: "",
        lessons_injected: [],
      },
      {
        id: "s-r2-verify",
        run_id: "run-conv",
        round_num: 2,
        kind: "verify",
        status: "running",
        summary: "Running pytest suite",
        duration_ms: 0,
        output_excerpt: "",
        diff_excerpt: "",
        lessons_injected: [],
        started_at: "2026-12-21T12:04:40Z",
        finished_at: null,
      },
    ];

    const findings: ReviewFinding[] = [
      {
        id: "f-r0-fixed",
        run_id: "run-conv",
        round_num: 0,
        severity: "blocker",
        category: "correctness",
        file_path: "app/parser.py",
        line: 22,
        title: "Missing cursor digit check",
        detail: "Guard int() conversion.",
        delta: "fixed",
        disposition: "active",
        disposition_reason: "",
        evidence_trace: "",
      },
      {
        id: "f-r0-recur",
        run_id: "run-conv",
        round_num: 0,
        severity: "major",
        category: "security",
        file_path: "app/auth.py",
        line: 45,
        title: "Unvalidated redirect URL target",
        detail: "Reject javascript URLs.",
        delta: "recurred",
        disposition: "active",
        disposition_reason: "",
        evidence_trace: "",
      },
      {
        id: "f-r0-escalate",
        run_id: "run-conv",
        round_num: 0,
        severity: "minor",
        category: "concurrency",
        file_path: "app/store.py",
        line: 90,
        title: "Lock release race on WAL checkpoint",
        detail: "Ensure finally unlocks.",
        delta: "escalated",
        disposition: "active",
        disposition_reason: "",
        evidence_trace: "",
      },
      {
        id: "f-r1-recur",
        run_id: "run-conv",
        round_num: 1,
        severity: "major",
        category: "security",
        file_path: "app/auth.py",
        line: 48,
        title: "Unvalidated redirect target scheme",
        detail: "Still accepts unsafe protocol.",
        origin_finding_id: "f-r0-recur",
        delta: "recurred",
        disposition: "active",
        disposition_reason: "",
        evidence_trace: "",
      },
      {
        id: "f-r1-escalate",
        run_id: "run-conv",
        round_num: 1,
        severity: "blocker",
        category: "concurrency",
        file_path: "app/store.py",
        line: 92,
        title: "WAL checkpoint lock release race causes deadlock",
        detail: "Escalated to blocker.",
        origin_finding_id: "f-r0-escalate",
        delta: "escalated",
        previous_severity: "minor",
        disposition: "active",
        disposition_reason: "",
        evidence_trace: "",
      },
      {
        id: "f-r1-new",
        run_id: "run-conv",
        round_num: 1,
        severity: "major",
        category: "typing",
        file_path: "app/models.py",
        line: 14,
        title: "Nullable field lacks default guard",
        detail: "Introduced in autofix round.",
        delta: "new",
        disposition: "active",
        disposition_reason: "",
        evidence_trace: "",
      },
      {
        id: "f-r1-refuted",
        run_id: "run-conv",
        round_num: 1,
        severity: "minor",
        category: "correctness",
        file_path: "app/utils.py",
        line: 8,
        title: "False positive missing import",
        detail: "Verifier proved import exists.",
        original_severity: "blocker",
        delta: null,
        disposition: "refuted_by_verifier",
        disposition_reason: "Static symbol check confirmed helper is imported.",
        evidence_trace: "",
      },
      {
        id: "f-r1-oos",
        run_id: "run-conv",
        round_num: 1,
        severity: "nit",
        category: "style",
        file_path: "docs/guide.md",
        line: 3,
        title: "Out of scope wording suggestion",
        detail: "Outside allowed paths.",
        original_severity: "major",
        delta: null,
        disposition: "downgraded_out_of_scope",
        disposition_reason: "File outside spec allowed_paths.",
        evidence_trace: "",
      },
    ];

    const groups = groupTimelineByRound(steps, findings, baseNow);
    expect(groups.map((g) => g.roundNum)).toEqual([0, 1, 2]);

    // Round 0 preserves both chronological coding attempts and separates micro-steps
    expect(groups[0].primarySteps.map((s) => s.id)).toEqual([
      "s-r0-code-timeout",
      "s-r0-code-cont",
      "s-r0-review",
    ]);
    expect(groups[0].microSteps.map((s) => s.kind)).toEqual([
      "path_check",
      "pr_sync",
    ]);
    expect(groups[0].severityCounts).toEqual({
      blocker: 1,
      major: 1,
      minor: 1,
      nit: 0,
      filtered: 0,
    });

    // Round 1 counts active vs filtered findings accurately
    expect(groups[1].severityCounts).toEqual({
      blocker: 1,
      major: 2,
      minor: 0,
      nit: 0,
      filtered: 2,
    });

    // Round 2 running verify step computes live elapsed 20_000ms (not frozen at 0ms)
    expect(groups[2].status).toBe("running");
    expect(groups[2].durationMs).toBe(20_000);

    // Backend-computed cross-round deltas are preserved directly without heuristics
    const byId = new Map(findings.map((item) => [item.id, item]));
    expect(isUnresolvedOrRecurred(byId.get("f-r0-fixed")!)).toBe(false);
    expect(isUnresolvedOrRecurred(byId.get("f-r1-refuted")!)).toBe(false);
    expect(isUnresolvedOrRecurred(byId.get("f-r1-oos")!)).toBe(false);
    expect(isUnresolvedOrRecurred(byId.get("f-r1-recur")!)).toBe(true);
    expect(isUnresolvedOrRecurred(byId.get("f-r1-escalate")!)).toBe(true);
    expect(isUnresolvedOrRecurred(byId.get("f-r1-new")!)).toBe(true);

    // Waterfall segments include all primary steps including running step elapsed time
    const waterfall = buildWaterfallSegments(
      steps,
      { codingMs: 225_000, reviewMs: 25_000, autofixMs: 25_000, verifyMs: 0 },
      baseNow,
    );
    expect(waterfall.map((seg) => seg.id)).toEqual([
      "s-r0-code-timeout",
      "s-r0-code-cont",
      "s-r0-review",
      "s-r1-autofix",
      "s-r1-review",
      "s-r2-verify",
    ]);
    expect(waterfall[waterfall.length - 1].durationMs).toBe(20_000);
  });
});

describe("ForgeCruise 3-View Engineering Console", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.history.replaceState(null, "", "/");
    vi.stubGlobal("fetch", createStandardFetchMock());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("renders Specs workbench Live Ops Strip, funnel filters, live active-run jump, 3 partitions, Runs & Harness badges, and theme toggle", async () => {
    const fetchMock = createStandardFetchMock();
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    // 1. Specs tab displays Active Pipeline count (5: REFACTOR-001, FEAT-001, FEAT-002, FEAT-003, FEAT-004),
    //    Runs tab shows live indicator (1), Harness shows unresolved count (1, excluding resolved SUG-002)
    const nav = screen.getByRole("navigation", { name: "Primary console views" });
    await waitFor(() => {
      expect(screen.getByText("Needs You (2)")).toBeInTheDocument();
    });
    expect(within(nav).getByText("Specs")).toBeInTheDocument();
    expect(within(nav).queryByText("Board")).not.toBeInTheDocument();
    expect(within(nav).getByLabelText("1 live run(s)")).toBeInTheDocument();

    // Verify listSpecs requested include_body=false for lightweight refreshes
    const specListCall = fetchMock.mock.calls.find(([url]) =>
      String(url).startsWith("/api/specs?"),
    );
    expect(specListCall).toBeDefined();
    expect(String(specListCall?.[0])).toContain("include_body=false");

    // 2. Partition isolation: Draft Pool and Archive items do not crowd Active Pipeline
    const table = screen.getByTestId("spec-table");
    expect(within(table).getByText("FEAT-002")).toBeInTheDocument();
    expect(within(table).getByText("FEAT-004")).toBeInTheDocument();
    expect(within(table).queryByText("DRAFT-001")).not.toBeInTheDocument();
    expect(within(table).queryByText("MERGED-001")).not.toBeInTheDocument();
    expect(within(table).queryByText("CLOSED-001")).not.toBeInTheDocument();

    // Runnable vs Blocked distinction with blocking upstream Spec ID
    expect(within(table).getAllByText("Runnable").length).toBeGreaterThanOrEqual(
      1,
    );
    expect(within(table).getAllByText("Blocked").length).toBeGreaterThanOrEqual(
      1,
    );
    expect(
      within(table).getByRole("button", {
        name: "Open upstream dependency FEAT-003",
      }),
    ).toBeInTheDocument();

    // 3. Funnel counter filtering on Live Ops Strip
    const funnelGroup = screen.getByRole("group", {
      name: "Pipeline funnel counters",
    });
    fireEvent.click(within(funnelGroup).getByRole("button", { name: /Runnable/i }));
    await waitFor(() => {
      expect(window.location.search).toContain("status=runnable");
    });
    expect(within(screen.getByTestId("spec-table")).getByText("FEAT-002")).toBeInTheDocument();
    expect(
      within(screen.getByTestId("spec-table")).queryByText("FEAT-004"),
    ).not.toBeInTheDocument();

    // Reset filter restores full Active Pipeline
    fireEvent.click(screen.getByRole("button", { name: "Reset" }));
    expect(within(screen.getByTestId("spec-table")).getByText("FEAT-004")).toBeInTheDocument();

    // 4. Switch to Draft Pool -> isolates DRAFT-001 and disables Stacks & DAG
    fireEvent.click(screen.getByRole("tab", { name: /Draft Pool/i }));
    await waitFor(() => {
      expect(window.location.search).toContain("partition=draft");
    });
    expect(
      within(screen.getByTestId("spec-table")).getByText("DRAFT-001"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("spec-table")).queryByText("FEAT-002"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Stacks & DAG/i }),
    ).toBeDisabled();

    // 5. Switch to Archive -> shows landed MERGED-001 and CLOSED-001
    fireEvent.click(screen.getByRole("tab", { name: /Archive/i }));
    await waitFor(() => {
      expect(window.location.search).toContain("partition=archive");
    });
    expect(
      within(screen.getByTestId("spec-table")).getByText("MERGED-001"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("spec-table")).getByText("CLOSED-001"),
    ).toBeInTheDocument();

    // 6. Live active-run shortcut pill jumps directly into Runs for run-live-003
    const liveRunsArea = screen.getByLabelText("Live active runs");
    const livePill = within(liveRunsArea).getByRole("button", {
      name: /FEAT-003 · verifying r1.*PR #18/i,
    });
    fireEvent.click(livePill);
    await waitFor(() => {
      expect(
        screen.getByText("Multi-Round Execution Timeline"),
      ).toBeInTheDocument();
    });
    expect(window.location.search).toContain("tab=runs");
    expect(window.location.search).toContain("run=run-live-003");
    expect(
      screen.getByText("Implemented live telemetry handler"),
    ).toBeInTheDocument();

    // 7. Harness view & Light/Dark theme toggle
    fireEvent.click(within(nav).getByRole("button", { name: /Harness/i }));
    await waitFor(() => {
      expect(
        screen.getByText("Advisory Improvement Suggestions"),
      ).toBeInTheDocument();
    });
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    fireEvent.click(screen.getByRole("button", { name: "Toggle theme" }));
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
  });

  it("lazily fetches SpecDrawer Markdown, toggles Rendered/Raw, lists full run history, and closes on Escape", async () => {
    const fetchMock = createStandardFetchMock();
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("Needs You (2)")).toBeInTheDocument();
    });

    // Click REFACTOR-001 to open drawer
    const needsYou = screen.getByLabelText("Needs You gates");
    fireEvent.click(within(needsYou).getByRole("button", { name: "REFACTOR-001" }));

    const dialog = await screen.findByRole("dialog", {
      name: "Spec details REFACTOR-001",
    });
    expect(window.location.search).toContain("spec=REFACTOR-001");

    // Verify lazy GET /api/specs/REFACTOR-001 was called and Rendered Markdown displays checklist & safe link
    await waitFor(() => {
      expect(
        within(dialog).getByText("1/2 completed"),
      ).toBeInTheDocument();
    });
    expect(
      fetchMock.mock.calls.some(([url]) =>
        String(url).includes("/api/specs/REFACTOR-001"),
      ),
    ).toBe(true);
    expect(
      within(dialog).getByRole("link", { name: "Reference Docs" }),
    ).toHaveAttribute("href", "https://example.com/wal");
    expect(
      within(dialog).queryByRole("link", { name: "Unsafe Link" }),
    ).not.toBeInTheDocument();

    // Displays Owner, Reviewers, Dispatch Mode, clickable external PR link, and full Run History (2 runs)
    expect(within(dialog).getByText("@bob, @carol")).toBeInTheDocument();
    expect(within(dialog).getByText("shared")).toBeInTheDocument();
    expect(
      within(dialog).getByRole("link", { name: /PR #2/i }),
    ).toHaveAttribute("href", "https://github.com/org/repo/pull/2");
    expect(within(dialog).getByText("run-001")).toBeInTheDocument();
    expect(within(dialog).getByText("run-000")).toBeInTheDocument();

    // Toggle Raw mode -> shows raw markdown syntax
    fireEvent.click(within(dialog).getByRole("button", { name: "Raw" }));
    expect(
      within(dialog).getByText(/## Goal\s+Optimize \*\*SQLite WAL\*\*/),
    ).toBeInTheDocument();

    // Navigate downstream to FEAT-001 and verify amber unmet upstream dependency pill
    fireEvent.click(within(dialog).getByRole("button", { name: "FEAT-001" }));
    const childDialog = await screen.findByRole("dialog", {
      name: "Spec details FEAT-001",
    });
    const upstreamPill = within(childDialog).getByRole("button", {
      name: /REFACTOR-001/i,
    });
    expect(upstreamPill.className).toContain("fc-pill-amber");

    // Pressing Escape closes the drawer cleanly
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });

    // Open FEAT-002 and verify emerald met upstream dependency pill (MERGED-001)
    fireEvent.click(screen.getByText("FEAT-002"));
    const metDialog = await screen.findByRole("dialog", {
      name: "Spec details FEAT-002",
    });
    const metPill = within(metDialog).getByRole("button", {
      name: /MERGED-001/i,
    });
    expect(metPill.className).toContain("fc-pill-emerald");
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  it("restores URL query state on load and supports table grouping, collapsing, and search across allowed_paths/PR/gate", async () => {
    window.history.replaceState(null, "", "/?partition=draft&q=docs/");
    render(<App />);

    // Initial load restores Draft Pool partition and search query matching allowed_paths
    await waitFor(() => {
      expect(
        screen.getByRole("tab", { name: /Draft Pool/i }),
      ).toHaveAttribute("aria-selected", "true");
    });
    expect(
      within(screen.getByTestId("spec-table")).getByText("DRAFT-001"),
    ).toBeInTheDocument();

    // Switch back to Active Pipeline and reset search
    fireEvent.click(screen.getByRole("tab", { name: /Active Pipeline/i }));
    fireEvent.click(screen.getByRole("button", { name: "Reset" }));

    // Search by PR number (#18) narrows to FEAT-003
    const searchInput = screen.getByLabelText("Search specs");
    fireEvent.change(searchInput, { target: { value: "#18" } });
    await waitFor(() => {
      expect(
        within(screen.getByTestId("spec-table")).getByText("FEAT-003"),
      ).toBeInTheDocument();
    });
    expect(
      within(screen.getByTestId("spec-table")).queryByText("FEAT-002"),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Reset" }));

    // Grouping by Owner & collapsing a group header
    const groupSelect = screen.getByLabelText("Group specs by");
    fireEvent.change(groupSelect, { target: { value: "owner" } });
    const aliceGroup = screen.getByLabelText("Spec group @alice");
    const aliceToggle = within(aliceGroup).getByRole("button", {
      name: /@alice/i,
    });
    expect(aliceToggle).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(aliceToggle);
    expect(aliceToggle).toHaveAttribute("aria-expanded", "false");
    expect(within(aliceGroup).queryByText("FEAT-002")).not.toBeInTheDocument();
  });

  it("supports PROMOTE filtering, Pending Promotion partition placement, Stacks & DAG topology hover, and member <-> Promotion navigation", async () => {
    const promoSpecs = [
      {
        id: "FIX-010",
        slug: "collab-part-one",
        title: "Land integration branch part one",
        kind: "fix",
        status: "merged",
        target_branch: "feat/multi-mode-collab",
        base_branch: "main",
        promote_from: null,
        wait_for_branch_specs: true,
        merge_strategy: null,
        integration_review: true,
        base_sync_strategy: "trial_merge",
        depends_on: [],
        owner: "alice",
        reviewers: [],
        dispatch_mode: "any",
        spec_review: false,
        spec_approved: false,
        allowed_paths: ["app/"],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "",
        file_path: "specs/archive/FIX-010-collab-part-one/spec.md",
        archived: true,
        dependents: ["FEAT-011", "PROMOTE-001"],
        unmet_dependencies: [],
        active_gate: null,
        gate_reason: "",
        suggested_cli: null,
        latest_run_id: null,
        latest_run_phase: null,
        latest_run_started_at: null,
        runs_count: 1,
        autofix_round: 0,
        pr_number: 10,
        pr_url: "local://pr/10",
        branch_member_ids: [],
        branch_merged_count: 0,
        branch_total_count: 0,
        pending_branch_specs: [],
        promotion_spec_id: "PROMOTE-001",
        landed_on_default_branch: false,
      },
      {
        id: "FEAT-011",
        slug: "collab-part-two",
        title: "Land integration branch part two",
        kind: "feat",
        status: "ready",
        target_branch: "feat/multi-mode-collab",
        base_branch: "main",
        promote_from: null,
        wait_for_branch_specs: true,
        merge_strategy: null,
        integration_review: true,
        base_sync_strategy: "trial_merge",
        depends_on: ["FIX-010"],
        owner: "bob",
        reviewers: [],
        dispatch_mode: "any",
        spec_review: false,
        spec_approved: true,
        allowed_paths: ["app/"],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "",
        file_path: "specs/active/FEAT-011-collab-part-two/spec.md",
        archived: false,
        dependents: ["PROMOTE-001"],
        unmet_dependencies: [],
        active_gate: null,
        gate_reason: "",
        suggested_cli: "forgecruise run once --spec FEAT-011",
        latest_run_id: null,
        latest_run_phase: null,
        latest_run_started_at: null,
        runs_count: 0,
        autofix_round: 0,
        pr_number: null,
        pr_url: null,
        branch_member_ids: [],
        branch_merged_count: 0,
        branch_total_count: 0,
        pending_branch_specs: [],
        promotion_spec_id: "PROMOTE-001",
        landed_on_default_branch: false,
      },
      {
        id: "PROMOTE-001",
        slug: "promote-multi-mode-collab",
        title: "Promote feat/multi-mode-collab into main",
        kind: "feat",
        status: "ready",
        target_branch: "main",
        base_branch: null,
        promote_from: "feat/multi-mode-collab",
        wait_for_branch_specs: true,
        merge_strategy: "merge",
        integration_review: true,
        base_sync_strategy: "trial_merge",
        depends_on: ["FIX-010", "FEAT-011"],
        owner: "alice",
        reviewers: ["bob"],
        dispatch_mode: "shared",
        spec_review: false,
        spec_approved: false,
        allowed_paths: [],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "",
        file_path: "specs/active/PROMOTE-001-promote-multi-mode-collab/spec.md",
        archived: false,
        dependents: [],
        unmet_dependencies: ["FEAT-011"],
        active_gate: null,
        gate_reason: "",
        suggested_cli: null,
        latest_run_id: null,
        latest_run_phase: null,
        latest_run_started_at: null,
        runs_count: 0,
        autofix_round: 0,
        pr_number: null,
        pr_url: null,
        branch_member_ids: ["FEAT-011", "FIX-010"],
        branch_merged_count: 1,
        branch_total_count: 2,
        pending_branch_specs: ["FEAT-011"],
        promotion_spec_id: null,
        landed_on_default_branch: false,
      },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        let payload: unknown = {};
        if (url.pathname === "/api/projects") payload = [];
        else if (url.pathname === "/api/overview")
          payload = { ...MOCK_OVERVIEW, needs_you_count: 0, active_runs_count: 0 };
        else if (url.pathname === "/api/specs") payload = promoSpecs;
        else if (url.pathname.startsWith("/api/specs/")) {
          const id = decodeURIComponent(url.pathname.slice("/api/specs/".length));
          const found = promoSpecs.find((s) => s.id === id);
          payload = found
            ? { ...found, body_markdown: `## Goal\nDetails for ${id}.\n` }
            : {};
        } else if (url.pathname === "/api/runs") payload = [];
        else if (url.pathname === "/api/harness") payload = MOCK_HARNESS;

        return {
          ok: true,
          status: 200,
          json: async () => payload,
        } as Response;
      }),
    );

    render(<App />);

    // Needs You banner is completely hidden when zero specs have active_gate
    await waitFor(() => {
      expect(screen.getByText("1/2 merged")).toBeInTheDocument();
    });
    expect(screen.queryByLabelText("Needs You gates")).not.toBeInTheDocument();

    // Pending Promotion appears in Active Pipeline funnel strip and Table
    const funnel = screen.getByRole("group", { name: "Pipeline funnel counters" });
    expect(
      within(funnel).getByRole("button", { name: /Pending Promotion/i }),
    ).toBeInTheDocument();

    // PROMOTE pill uses overflow-hidden / max-w-full to prevent horizontal pill overflow
    const promoBranchPill = screen
      .getByText("feat/multi-mode-collab -> main")
      .closest("span.fc-pill");
    expect(promoBranchPill?.className).toContain("overflow-hidden");
    expect(promoBranchPill?.className).toContain("max-w-full");

    // Kind = promote filters strictly to PROMOTE-001
    const kindGroup = screen.getByRole("group", { name: "Filter by kind" });
    fireEvent.click(within(kindGroup).getByRole("button", { name: /promote/i }));
    await waitFor(() => {
      expect(window.location.search).toContain("kind=promote");
    });
    const table = screen.getByTestId("spec-table");
    expect(within(table).getByText("PROMOTE-001")).toBeInTheDocument();
    expect(within(table).queryByText("FIX-010")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Reset" }));

    // Switch to Stacks & DAG view
    fireEvent.click(screen.getByRole("button", { name: /Stacks & DAG/i }));
    await waitFor(() => {
      expect(screen.getByTestId("stacks-dag-view")).toBeInTheDocument();
    });
    expect(window.location.search).toContain("view=stacks");

    const stackSection = screen.getByLabelText("Stack feat/multi-mode-collab");
    const fixNode = stackSection.querySelector('[data-dag-node="FIX-010"]')!;
    const featNode = stackSection.querySelector('[data-dag-node="FEAT-011"]')!;
    const promoNode = stackSection.querySelector('[data-dag-node="PROMOTE-001"]')!;

    // Topological depth layout: FIX-010 (depth 0) -> FEAT-011 (depth 1) -> PROMOTE-001 (depth 2)
    expect(
      fixNode.closest("[data-dag-depth]")?.getAttribute("data-dag-depth"),
    ).toBe("0");
    expect(
      featNode.closest("[data-dag-depth]")?.getAttribute("data-dag-depth"),
    ).toBe("1");
    expect(
      promoNode.closest("[data-dag-depth]")?.getAttribute("data-dag-depth"),
    ).toBe("2");

    // Hovering FEAT-011 highlights upstream FIX-010 (amber) and downstream PROMOTE-001 (blue)
    fireEvent.mouseEnter(featNode);
    expect(featNode.getAttribute("data-highlight")).toBe("self");
    expect(fixNode.getAttribute("data-highlight")).toBe("upstream");
    expect(promoNode.getAttribute("data-highlight")).toBe("downstream");
    fireEvent.mouseLeave(featNode);
    expect(fixNode.getAttribute("data-highlight")).toBe("none");

    // Click PROMOTE-001 node -> open drawer -> navigate to member FIX-010 -> back to PROMOTE-001
    fireEvent.click(promoNode);
    const promoDialog = await screen.findByRole("dialog", {
      name: "Spec details PROMOTE-001",
    });
    expect(within(promoDialog).getByText("strategy: merge")).toBeInTheDocument();

    fireEvent.click(
      within(promoDialog).getByRole("button", {
        name: "Open branch member FIX-010",
      }),
    );
    const memberDialog = await screen.findByRole("dialog", {
      name: "Spec details FIX-010",
    });
    expect(within(memberDialog).getByText("Base Branch")).toBeInTheDocument();

    fireEvent.click(
      within(memberDialog).getByRole("button", {
        name: "Open promotion spec PROMOTE-001",
      }),
    );
    await waitFor(() => {
      expect(
        screen.getByRole("dialog", { name: "Spec details PROMOTE-001" }),
      ).toBeInTheDocument();
    });
  });

  it("supports multi-project switching, owner filtering (All/Mine/member), and remote Dispatch failure + ADE badges", async () => {
    const multiProjects = [
      {
        project_id: "alpha",
        project_name: "alpha-service",
        host: "github",
        runner: "antigravity",
        default_branch: "main",
        specs_count: 1,
        needs_you_count: 1,
        active_runs_count: 0,
        repo_url: "https://github.com/org/alpha.git",
      },
      {
        project_id: "beta",
        project_name: "beta-api",
        host: "gitlab",
        runner: "codex",
        default_branch: "main",
        specs_count: 1,
        needs_you_count: 0,
        active_runs_count: 1,
        repo_url: "https://gitlab.com/org/beta.git",
      },
    ];

    const multiSpecs = [
      {
        id: "FIX-101",
        project_id: "alpha",
        slug: "remote-laptop-failure",
        title: "Repair auth middleware timeout",
        kind: "fix",
        status: "needs_human",
        target_branch: "main",
        owner: "alice",
        reviewers: [],
        dispatch_mode: "local",
        depends_on: [],
        spec_review: false,
        spec_approved: false,
        allowed_paths: ["src/"],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "",
        file_path: "specs/active/FIX-101-remote-laptop-failure/spec.md",
        archived: false,
        dependents: [],
        unmet_dependencies: [],
        active_gate: "circuit_breaker_tripped",
        gate_reason: "Local Dispatch verification failed after 2 autofix rounds",
        suggested_cli: "forgecruise run retry FIX-101 --project alpha",
        latest_run_id: "run-101",
        latest_run_phase: "needs_human",
        latest_run_started_at: "2026-12-21T08:00:00Z",
        runs_count: 1,
        autofix_round: 2,
        pr_number: null,
        pr_url: null,
        landed_on_default_branch: false,
        handoff_stage: "dispatch",
        handoff_state: "needs_human",
        executor_host: "macbook-alice",
        dispatch_error_excerpt: "AssertionError: token refresh returned 500",
        handoff: {
          project_id: "alpha",
          spec_id: "FIX-101",
          spec_sha: "abc123",
          owner: "alice",
          executor_host: "macbook-alice",
          stage: "dispatch",
          state: "needs_human",
          gate: "circuit_breaker_tripped",
          reason: "Local Dispatch verification failed after 2 autofix rounds",
          error_excerpt: "AssertionError: token refresh returned 500",
          ade_provider: "orca",
          ade_workspace_ref: "orca-ws-alpha",
          ade_session_ref: "sess-alpha-01",
        },
      },
      {
        id: "FEAT-202",
        project_id: "beta",
        slug: "gitlab-converge-job",
        title: "Streamline GitLab converge worker",
        kind: "feat",
        status: "active",
        target_branch: "main",
        owner: "bob",
        reviewers: [],
        dispatch_mode: "shared",
        depends_on: [],
        spec_review: true,
        spec_approved: true,
        allowed_paths: ["pkg/"],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "",
        file_path: "specs/active/FEAT-202-gitlab-converge-job/spec.md",
        archived: false,
        dependents: [],
        unmet_dependencies: [],
        active_gate: null,
        gate_reason: "",
        suggested_cli: null,
        latest_run_id: "run-202",
        latest_run_phase: "in_review",
        latest_run_started_at: new Date(Date.now() - 20_000).toISOString(),
        runs_count: 1,
        autofix_round: 0,
        pr_number: 42,
        pr_url: "https://gitlab.com/org/beta/-/merge_requests/42",
        landed_on_default_branch: false,
        handoff_stage: "converge",
        handoff_state: "converging",
        executor_host: "ci-runner-01",
        dispatch_error_excerpt: null,
        handoff: null,
      },
    ];

    const multiRuns = [
      {
        ...MOCK_RUNS[1],
        id: "run-101",
        project_id: "alpha",
        spec_id: "FIX-101",
        stage: "dispatch",
        phase: "needs_human",
        executor_host: "macbook-alice",
        ade_provider: "orca",
        ade_workspace_ref: "orca-ws-alpha",
        coding_session_ref: "sess-alpha-01",
      },
      {
        ...MOCK_RUNS[0],
        id: "run-202",
        project_id: "beta",
        spec_id: "FEAT-202",
        stage: "converge",
        phase: "in_review",
        executor_host: "ci-runner-01",
        ade_provider: null,
        ade_workspace_ref: null,
        coding_session_ref: null,
      },
    ];

    window.localStorage.setItem("fc-owner-handle", "alice");

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const parsed = new URL(String(input), "http://localhost");
      const proj = parsed.searchParams.get("project");
      const owner = parsed.searchParams.get("owner");

      const filterSpec = (s: (typeof multiSpecs)[number]) =>
        (!proj || s.project_id === proj) &&
        (!owner || (s.owner ?? "").toLowerCase() === owner.toLowerCase());

      const filteredSpecs = multiSpecs.filter(filterSpec);
      const specOwners = new Map(
        multiSpecs.map((s) => [`${s.project_id}:${s.id}`, s.owner]),
      );
      const filteredRuns = multiRuns.filter(
        (r) =>
          (!proj || r.project_id === proj) &&
          (!owner ||
            (specOwners.get(`${r.project_id}:${r.spec_id}`) ?? "").toLowerCase() ===
              owner.toLowerCase()),
      );

      let payload: unknown = {};
      if (parsed.pathname === "/api/projects") {
        payload = multiProjects;
      } else if (parsed.pathname === "/api/overview") {
        payload = {
          ...MOCK_OVERVIEW,
          project_name: proj ?? "engineering-specs",
          workspace_mode: "multi_project",
          needs_you_count: filteredSpecs.filter((s) => s.active_gate != null)
            .length,
          active_runs_count: filteredRuns.filter((r) => r.phase === "in_review")
            .length,
        };
      } else if (parsed.pathname === "/api/specs") {
        payload = filteredSpecs;
      } else if (parsed.pathname.startsWith("/api/specs/")) {
        const id = decodeURIComponent(parsed.pathname.slice("/api/specs/".length));
        const matched = multiSpecs.find((s) => s.id === id);
        payload = matched
          ? { ...matched, body_markdown: `## Goal\nDetails for ${id}.\n` }
          : {};
      } else if (parsed.pathname === "/api/runs") {
        payload = filteredRuns;
      } else if (parsed.pathname === "/api/runs/run-101") {
        payload = { ...multiRuns[0], steps: [], findings: [] };
      } else if (parsed.pathname === "/api/runs/run-202") {
        payload = { ...multiRuns[1], steps: [], findings: [] };
      } else if (parsed.pathname === "/api/harness") {
        payload = {
          ...MOCK_HARNESS,
          telemetry: {
            ...MOCK_HARNESS.telemetry,
            total_runs: filteredRuns.length,
          },
        };
      }

      return {
        ok: true,
        status: 200,
        json: async () => payload,
      } as Response;
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    // 1. All Projects view shows remote Dispatch failure banner & ADE badges
    const needsYouSection = await screen.findByLabelText("Needs You gates");
    expect(within(needsYouSection).getByText("FIX-101")).toBeInTheDocument();
    expect(
      within(needsYouSection).getByText("Local Dispatch · macbook-alice"),
    ).toBeInTheDocument();
    expect(
      within(needsYouSection).getByText("AssertionError: token refresh returned 500"),
    ).toBeInTheDocument();
    expect(within(needsYouSection).getByText("ADE: orca")).toBeInTheDocument();
    expect(within(needsYouSection).getByText("ws: orca-ws-alpha")).toBeInTheDocument();
    expect(within(needsYouSection).getByText("session: sess-alpha-01")).toBeInTheDocument();

    // Beta's active row shows Shared Converge badge without ADE badges
    const table = screen.getByTestId("spec-table");
    expect(within(table).getByText("FEAT-202")).toBeInTheDocument();
    expect(
      within(table).getByText("Shared Converge · ci-runner-01"),
    ).toBeInTheDocument();

    // 2. Switch project to beta -> URL syncs ?project=beta and filters out alpha
    const projectSelect = screen.getByLabelText("Filter by project");
    fireEvent.change(projectSelect, { target: { value: "beta" } });
    await waitFor(() => {
      expect(window.location.search).toContain("project=beta");
    });
    await waitFor(() => {
      expect(screen.queryByText("FIX-101")).not.toBeInTheDocument();
    });
    expect(screen.getByText("FEAT-202")).toBeInTheDocument();

    // 3. Switch back to All Projects, then select Owner = Mine (@alice)
    fireEvent.change(projectSelect, { target: { value: "" } });
    await waitFor(() => {
      expect(screen.getAllByText("FIX-101").length).toBeGreaterThanOrEqual(1);
    });

    const ownerSelect = screen.getByLabelText("Filter by owner");
    fireEvent.change(ownerSelect, { target: { value: "__mine__" } });
    await waitFor(() => {
      expect(window.location.search).toContain("owner=alice");
    });
    await waitFor(() => {
      expect(screen.queryByText("FEAT-202")).not.toBeInTheDocument();
    });

    // Switch to Runs view under Mine (@alice)
    fireEvent.click(screen.getByRole("button", { name: /Runs/i }));
    await waitFor(() => {
      expect(
        screen.getAllByText("Local Dispatch · macbook-alice").length,
      ).toBeGreaterThanOrEqual(1);
      expect(screen.getByText("ADE: orca")).toBeInTheDocument();
    });

    // Switch Owner filter to @bob -> shows beta run only
    fireEvent.change(ownerSelect, { target: { value: "bob" } });
    await waitFor(() => {
      expect(window.location.search).toContain("owner=bob");
    });
    await waitFor(() => {
      expect(
        screen.getAllByText("Shared Converge · ci-runner-01").length,
      ).toBeGreaterThanOrEqual(1);
      expect(screen.queryByText("ADE: orca")).not.toBeInTheDocument();
    });

    // 4. SpecsView owner filter synchronizes with URL & header and never strands stale hidden filters across project/owner switches
    fireEvent.click(screen.getByRole("button", { name: /Specs/i }));
    const specsOwnerSelect = (await screen.findByLabelText(
      "Filter specs by owner",
    )) as HTMLSelectElement;
    expect(specsOwnerSelect.value).toBe("bob");
    expect(
      within(screen.getByTestId("spec-table")).getByText("FEAT-202"),
    ).toBeInTheDocument();

    // Selecting @alice in SpecsView's owner dropdown updates ?owner=alice
    fireEvent.change(specsOwnerSelect, { target: { value: "alice" } });
    await waitFor(() => {
      expect(window.location.search).toContain("owner=alice");
    });
    await waitFor(() => {
      expect(
        within(screen.getByTestId("spec-table")).getByText("FIX-101"),
      ).toBeInTheDocument();
    });
    expect(
      within(screen.getByTestId("spec-table")).queryByText("FEAT-202"),
    ).not.toBeInTheDocument();

    // Switch top-header project to beta (no @alice specs): dropdown stays visible with value="alice" and can clear back to "all"
    fireEvent.change(projectSelect, { target: { value: "beta" } });
    await waitFor(() => {
      expect(window.location.search).toContain("project=beta");
      expect(window.location.search).toContain("owner=alice");
    });
    const specsOwnerAfterProjectSwitch = (await screen.findByLabelText(
      "Filter specs by owner",
    )) as HTMLSelectElement;
    expect(specsOwnerAfterProjectSwitch.value).toBe("alice");

    // Switching top-header owner to @bob cleanly displays beta's FEAT-202 without stale local filtering
    fireEvent.change(ownerSelect, { target: { value: "bob" } });
    await waitFor(() => {
      expect(window.location.search).toContain("owner=bob");
    });
    await waitFor(() => {
      expect(
        within(screen.getByTestId("spec-table")).getByText("FEAT-202"),
      ).toBeInTheDocument();
    });
    expect(
      (screen.getByLabelText("Filter specs by owner") as HTMLSelectElement)
        .value,
    ).toBe("bob");

    // Selecting "Any Owner" in SpecsView clears ?owner= from URL
    fireEvent.change(screen.getByLabelText("Filter specs by owner"), {
      target: { value: "all" },
    });
    await waitFor(() => {
      expect(window.location.search).not.toContain("owner=");
    });
  });

  it("isolates multi-project Stacks & DAG grouping, topological depths, and hover highlighting when projects share branch names and Spec IDs", async () => {
    const sharedProjects = [
      {
        project_id: "alpha",
        project_name: "alpha-service",
        host: "github",
        runner: "antigravity",
        default_branch: "main",
        specs_count: 4,
        needs_you_count: 0,
        active_runs_count: 0,
      },
      {
        project_id: "beta",
        project_name: "beta-api",
        host: "github",
        runner: "codex",
        default_branch: "main",
        specs_count: 4,
        needs_you_count: 0,
        active_runs_count: 0,
      },
    ];

    const collidingSpecs = [
      // Alpha integration stack on feat/auth
      {
        id: "FEAT-001",
        project_id: "alpha",
        slug: "alpha-auth-member",
        title: "Alpha OAuth middleware",
        kind: "feat",
        status: "ready",
        target_branch: "feat/auth",
        promote_from: null,
        depends_on: [],
        owner: "alice",
        reviewers: [],
        dispatch_mode: "any",
        spec_review: false,
        spec_approved: true,
        allowed_paths: ["src/"],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "",
        file_path: "specs/active/FEAT-001/spec.md",
        archived: false,
        dependents: ["PROMOTE-001"],
        unmet_dependencies: [],
        active_gate: null,
        gate_reason: "",
        suggested_cli: null,
        latest_run_id: null,
        latest_run_phase: null,
        latest_run_started_at: null,
        runs_count: 0,
        autofix_round: 0,
        pr_number: null,
        pr_url: null,
        branch_member_ids: [],
        branch_merged_count: 0,
        branch_total_count: 0,
        pending_branch_specs: [],
        promotion_spec_id: "PROMOTE-001",
        landed_on_default_branch: false,
      },
      {
        id: "PROMOTE-001",
        project_id: "alpha",
        slug: "alpha-promote-auth",
        title: "Promote alpha feat/auth to main",
        kind: "feat",
        status: "ready",
        target_branch: "main",
        promote_from: "feat/auth",
        depends_on: ["FEAT-001"],
        owner: "alice",
        reviewers: [],
        dispatch_mode: "shared",
        spec_review: false,
        spec_approved: true,
        allowed_paths: [],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "",
        file_path: "specs/active/PROMOTE-001/spec.md",
        archived: false,
        dependents: [],
        unmet_dependencies: ["FEAT-001"],
        active_gate: null,
        gate_reason: "",
        suggested_cli: null,
        latest_run_id: null,
        latest_run_phase: null,
        latest_run_started_at: null,
        runs_count: 0,
        autofix_round: 0,
        pr_number: null,
        pr_url: null,
        branch_member_ids: ["FEAT-001"],
        branch_merged_count: 0,
        branch_total_count: 1,
        pending_branch_specs: ["FEAT-001"],
        promotion_spec_id: null,
        landed_on_default_branch: false,
      },
      // Beta integration stack ALSO on feat/auth with same Spec IDs
      {
        id: "FEAT-001",
        project_id: "beta",
        slug: "beta-auth-member",
        title: "Beta JWT validator",
        kind: "feat",
        status: "ready",
        target_branch: "feat/auth",
        promote_from: null,
        depends_on: [],
        owner: "bob",
        reviewers: [],
        dispatch_mode: "any",
        spec_review: false,
        spec_approved: true,
        allowed_paths: ["pkg/"],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "",
        file_path: "specs/active/FEAT-001/spec.md",
        archived: false,
        dependents: ["PROMOTE-001"],
        unmet_dependencies: [],
        active_gate: null,
        gate_reason: "",
        suggested_cli: null,
        latest_run_id: null,
        latest_run_phase: null,
        latest_run_started_at: null,
        runs_count: 0,
        autofix_round: 0,
        pr_number: null,
        pr_url: null,
        branch_member_ids: [],
        branch_merged_count: 0,
        branch_total_count: 0,
        pending_branch_specs: [],
        promotion_spec_id: "PROMOTE-001",
        landed_on_default_branch: false,
      },
      {
        id: "PROMOTE-001",
        project_id: "beta",
        slug: "beta-promote-auth",
        title: "Promote beta feat/auth to main",
        kind: "feat",
        status: "ready",
        target_branch: "main",
        promote_from: "feat/auth",
        depends_on: ["FEAT-001"],
        owner: "bob",
        reviewers: [],
        dispatch_mode: "shared",
        spec_review: false,
        spec_approved: true,
        allowed_paths: [],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "",
        file_path: "specs/active/PROMOTE-001/spec.md",
        archived: false,
        dependents: [],
        unmet_dependencies: ["FEAT-001"],
        active_gate: null,
        gate_reason: "",
        suggested_cli: null,
        latest_run_id: null,
        latest_run_phase: null,
        latest_run_started_at: null,
        runs_count: 0,
        autofix_round: 0,
        pr_number: null,
        pr_url: null,
        branch_member_ids: ["FEAT-001"],
        branch_merged_count: 0,
        branch_total_count: 1,
        pending_branch_specs: ["FEAT-001"],
        promotion_spec_id: null,
        landed_on_default_branch: false,
      },
      // Standalone specs sharing FEAT-002 across alpha (depth 0 -> FEAT-003) and beta (FEAT-000 -> depth 1)
      {
        id: "FEAT-002",
        project_id: "alpha",
        slug: "alpha-root",
        title: "Alpha standalone root",
        kind: "feat",
        status: "ready",
        target_branch: "main",
        promote_from: null,
        depends_on: [],
        owner: "alice",
        reviewers: [],
        dispatch_mode: "any",
        spec_review: false,
        spec_approved: true,
        allowed_paths: ["src/"],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "",
        file_path: "specs/active/FEAT-002/spec.md",
        archived: false,
        dependents: ["FEAT-003"],
        unmet_dependencies: [],
        active_gate: null,
        gate_reason: "",
        suggested_cli: null,
        latest_run_id: null,
        latest_run_phase: null,
        latest_run_started_at: null,
        runs_count: 0,
        autofix_round: 0,
        pr_number: null,
        pr_url: null,
        landed_on_default_branch: false,
      },
      {
        id: "FEAT-003",
        project_id: "alpha",
        slug: "alpha-child",
        title: "Alpha standalone child",
        kind: "feat",
        status: "ready",
        target_branch: "main",
        promote_from: null,
        depends_on: ["FEAT-002"],
        owner: "alice",
        reviewers: [],
        dispatch_mode: "any",
        spec_review: false,
        spec_approved: true,
        allowed_paths: ["src/"],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "",
        file_path: "specs/active/FEAT-003/spec.md",
        archived: false,
        dependents: [],
        unmet_dependencies: ["FEAT-002"],
        active_gate: null,
        gate_reason: "",
        suggested_cli: null,
        latest_run_id: null,
        latest_run_phase: null,
        latest_run_started_at: null,
        runs_count: 0,
        autofix_round: 0,
        pr_number: null,
        pr_url: null,
        landed_on_default_branch: false,
      },
      {
        id: "FEAT-000",
        project_id: "beta",
        slug: "beta-prereq",
        title: "Beta standalone prerequisite",
        kind: "feat",
        status: "ready",
        target_branch: "main",
        promote_from: null,
        depends_on: [],
        owner: "bob",
        reviewers: [],
        dispatch_mode: "any",
        spec_review: false,
        spec_approved: true,
        allowed_paths: ["pkg/"],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "",
        file_path: "specs/active/FEAT-000/spec.md",
        archived: false,
        dependents: ["FEAT-002"],
        unmet_dependencies: [],
        active_gate: null,
        gate_reason: "",
        suggested_cli: null,
        latest_run_id: null,
        latest_run_phase: null,
        latest_run_started_at: null,
        runs_count: 0,
        autofix_round: 0,
        pr_number: null,
        pr_url: null,
        landed_on_default_branch: false,
      },
      {
        id: "FEAT-002",
        project_id: "beta",
        slug: "beta-dependent",
        title: "Beta standalone dependent",
        kind: "feat",
        status: "ready",
        target_branch: "main",
        promote_from: null,
        depends_on: ["FEAT-000"],
        owner: "bob",
        reviewers: [],
        dispatch_mode: "any",
        spec_review: false,
        spec_approved: true,
        allowed_paths: ["pkg/"],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "",
        file_path: "specs/active/FEAT-002/spec.md",
        archived: false,
        dependents: [],
        unmet_dependencies: ["FEAT-000"],
        active_gate: null,
        gate_reason: "",
        suggested_cli: null,
        latest_run_id: null,
        latest_run_phase: null,
        latest_run_started_at: null,
        runs_count: 0,
        autofix_round: 0,
        pr_number: null,
        pr_url: null,
        landed_on_default_branch: false,
      },
    ];

    window.history.replaceState(null, "", "/?view=stacks");

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        let payload: unknown = {};
        if (url.pathname === "/api/projects") payload = sharedProjects;
        else if (url.pathname === "/api/overview")
          payload = {
            ...MOCK_OVERVIEW,
            project_name: "engineering-specs",
            workspace_mode: "multi_project",
            needs_you_count: 0,
            active_runs_count: 0,
          };
        else if (url.pathname === "/api/specs") payload = collidingSpecs;
        else if (url.pathname === "/api/runs") payload = [];
        else if (url.pathname === "/api/harness") payload = MOCK_HARNESS;

        return {
          ok: true,
          status: 200,
          json: async () => payload,
        } as Response;
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId("stacks-dag-view")).toBeInTheDocument();
    });

    // 1. Separate integration stacks per (project_id, branch), each showing its project badge and keeping its own promotion spec
    const alphaStack = screen.getByLabelText("Stack alpha feat/auth");
    const betaStack = screen.getByLabelText("Stack beta feat/auth");
    expect(within(alphaStack).getByText("Alpha OAuth middleware")).toBeInTheDocument();
    expect(within(alphaStack).getByText("Promote alpha feat/auth to main")).toBeInTheDocument();
    expect(within(alphaStack).queryByText("Beta JWT validator")).not.toBeInTheDocument();
    expect(within(betaStack).getByText("Beta JWT validator")).toBeInTheDocument();
    expect(within(betaStack).getByText("Promote beta feat/auth to main")).toBeInTheDocument();
    expect(within(betaStack).queryByText("Alpha OAuth middleware")).not.toBeInTheDocument();

    // Neither promotion spec leaked into Standalone
    const standaloneStack = screen.getByLabelText("Stack Standalone (main)");
    expect(
      standaloneStack.querySelector('[data-dag-node="PROMOTE-001"]'),
    ).toBeNull();

    // 2. Topological columns in Standalone isolate colliding FEAT-002 IDs by project
    const alphaFeat2 = standaloneStack.querySelector(
      '[data-dag-key="alpha:FEAT-002"]',
    )!;
    const alphaFeat3 = standaloneStack.querySelector(
      '[data-dag-key="alpha:FEAT-003"]',
    )!;
    const betaFeat0 = standaloneStack.querySelector(
      '[data-dag-key="beta:FEAT-000"]',
    )!;
    const betaFeat2 = standaloneStack.querySelector(
      '[data-dag-key="beta:FEAT-002"]',
    )!;

    expect(
      alphaFeat2.closest("[data-dag-depth]")?.getAttribute("data-dag-depth"),
    ).toBe("0");
    expect(
      alphaFeat3.closest("[data-dag-depth]")?.getAttribute("data-dag-depth"),
    ).toBe("1");
    expect(
      betaFeat0.closest("[data-dag-depth]")?.getAttribute("data-dag-depth"),
    ).toBe("0");
    expect(
      betaFeat2.closest("[data-dag-depth]")?.getAttribute("data-dag-depth"),
    ).toBe("1");

    // 3. Hovering alpha:FEAT-002 highlights ONLY alpha:FEAT-002 (self) and alpha:FEAT-003 (downstream), dimming beta:FEAT-002 and beta:FEAT-000
    fireEvent.mouseEnter(alphaFeat2);
    expect(alphaFeat2.getAttribute("data-highlight")).toBe("self");
    expect(alphaFeat3.getAttribute("data-highlight")).toBe("downstream");
    expect(betaFeat2.getAttribute("data-highlight")).toBe("dimmed");
    expect(betaFeat0.getAttribute("data-highlight")).toBe("dimmed");
    fireEvent.mouseLeave(alphaFeat2);

    // 4. Hovering alpha:FEAT-001 highlights alpha:PROMOTE-001 (downstream) and dims beta:FEAT-001 & beta:PROMOTE-001
    const alphaFeat1 = alphaStack.querySelector('[data-dag-key="alpha:FEAT-001"]')!;
    const alphaPromo = alphaStack.querySelector('[data-dag-key="alpha:PROMOTE-001"]')!;
    const betaFeat1 = betaStack.querySelector('[data-dag-key="beta:FEAT-001"]')!;
    const betaPromo = betaStack.querySelector('[data-dag-key="beta:PROMOTE-001"]')!;

    fireEvent.mouseEnter(alphaFeat1);
    expect(alphaFeat1.getAttribute("data-highlight")).toBe("self");
    expect(alphaPromo.getAttribute("data-highlight")).toBe("downstream");
    expect(betaFeat1.getAttribute("data-highlight")).toBe("dimmed");
    expect(betaPromo.getAttribute("data-highlight")).toBe("dimmed");
    fireEvent.mouseLeave(alphaFeat1);
  });

  it("debounces and scopes SSE refreshes by event_type", async () => {
    vi.useFakeTimers();

    type ListenerMap = Map<string, EventListener[]>;
    const instances: Array<{ listeners: ListenerMap }> = [];

    class MockEventSource {
      onopen: (() => void) | null = null;
      onerror: (() => void) | null = null;
      onmessage: ((evt: MessageEvent) => void) | null = null;
      listeners: ListenerMap = new Map();

      constructor(_url: string) {
        instances.push({ listeners: this.listeners });
      }

      addEventListener(type: string, listener: EventListener) {
        const list = this.listeners.get(type) ?? [];
        list.push(listener);
        this.listeners.set(type, list);
      }

      removeEventListener(type: string, listener: EventListener) {
        const list = this.listeners.get(type) ?? [];
        this.listeners.set(
          type,
          list.filter((fn) => fn !== listener),
        );
      }

      close() {
        // no-op
      }
    }

    const fetchMock = createStandardFetchMock();
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("EventSource", MockEventSource);

    render(<App />);

    // Flush initial load microtasks so overview watermark seeds SSE subscription
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    const source = instances[0];
    expect(source).toBeDefined();
    fetchMock.mockClear();

    // 1. Emit lesson.updated -> after 300ms debounce, /api/harness and /api/overview refresh
    act(() => {
      for (const fn of source.listeners.get("lesson.updated") ?? []) {
        fn(new Event("lesson.updated"));
      }
    });
    expect(fetchMock).not.toHaveBeenCalled();

    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
    });

    const lessonUrls = fetchMock.mock.calls.map(([u]) => String(u)).sort();
    expect(lessonUrls).toEqual(["/api/harness", "/api/overview"]);

    fetchMock.mockClear();

    // 2. Burst of run.phase_changed events coalesces into 1 overview + specs + runs refresh (no harness)
    act(() => {
      for (let i = 0; i < 4; i++) {
        for (const fn of source.listeners.get("run.phase_changed") ?? []) {
          fn(new Event("run.phase_changed"));
        }
      }
    });

    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
    });

    const runUrls = fetchMock.mock.calls.map(([u]) => String(u)).sort();
    expect(runUrls).toEqual([
      "/api/overview",
      "/api/runs",
      "/api/specs?include_body=false",
    ]);

    fetchMock.mockClear();

    // 3. Emit spec.approved -> refreshes overview, projects, and specs summary
    act(() => {
      for (const fn of source.listeners.get("spec.approved") ?? []) {
        fn(new Event("spec.approved"));
      }
    });

    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
    });

    const specUrls = fetchMock.mock.calls.map(([u]) => String(u)).sort();
    expect(specUrls).toEqual([
      "/api/overview",
      "/api/projects",
      "/api/specs?include_body=false",
    ]);

    fetchMock.mockClear();

    // 4. Emit terminal run.merged -> refreshes harness and projects alongside overview/specs/runs
    act(() => {
      for (const fn of source.listeners.get("run.merged") ?? []) {
        fn(new Event("run.merged"));
      }
    });

    await act(async () => {
      vi.advanceTimersByTime(320);
      await Promise.resolve();
    });

    const terminalUrls = fetchMock.mock.calls.map(([u]) => String(u)).sort();
    expect(terminalUrls).toEqual([
      "/api/harness",
      "/api/overview",
      "/api/projects",
      "/api/runs",
      "/api/specs?include_body=false",
    ]);
  });

  it("upgrades Runs view with search/phase filters, live ticking timer, stage waterfall, clickable PR, Changed Files, and round-grouped inline findings convergence", async () => {
    const startedAgoIso = new Date(Date.now() - 200_000).toISOString();
    const runningStepIso = new Date(Date.now() - 18_000).toISOString();

    const richRuns = [
      {
        ...MOCK_RUNS[0],
        id: "run-live-777",
        spec_id: "FEAT-003",
        phase: "verifying",
        target_branch: "main",
        pr_number: 77,
        pr_url: "https://github.com/org/repo/pull/77",
        head_sha: "abcdef1234567890abcdef1234567890abcdef12",
        coding_ms: 95_000,
        review_ms: 32_000,
        autofix_ms: 48_000,
        verify_ms: 0,
        changed_files: [
          "web/src/views/RunsView.tsx",
          "web/src/utils/timeline.ts",
        ],
        started_at: startedAgoIso,
        finished_at: null,
      },
      {
        ...MOCK_RUNS[1],
        id: "run-conv-200",
        spec_id: "REFACTOR-001",
        phase: "needs_human",
        target_branch: "release/1.2",
        pr_number: 200,
        pr_url: "https://github.com/org/repo/pull/200",
        coding_ms: 125_000,
        review_ms: 45_000,
        autofix_ms: 35_000,
        verify_ms: 61_000,
        changed_files: ["app/store.py", "app/auth.py"],
      },
      {
        ...MOCK_RUNS[2],
        id: "run-merged-100",
        spec_id: "MERGED-001",
        phase: "merged",
        target_branch: "main",
        pr_number: 100,
        pr_url: "https://github.com/org/repo/pull/100",
        coding_ms: 15_000,
        review_ms: 10_000,
        autofix_ms: 0,
        verify_ms: 12_000,
        changed_files: ["app/core.py"],
      },
      {
        ...MOCK_RUNS[2],
        id: "run-abort-050",
        spec_id: "CLOSED-001",
        phase: "aborted",
        target_branch: "feat/old",
        pr_number: null,
        pr_url: null,
        coding_ms: 18_000,
        review_ms: 0,
        autofix_ms: 0,
        verify_ms: 0,
        changed_files: [],
      },
    ];

    const richDetails: Record<string, unknown> = {
      "run-live-777": {
        ...richRuns[0],
        steps: [
          {
            id: "step-r0-code-1",
            run_id: "run-live-777",
            round_num: 0,
            kind: "coding",
            status: "failed",
            summary: "First coding attempt timed out with partial progress",
            duration_ms: 60_000,
            output_excerpt: "partial worktree changes kept",
            diff_excerpt: "+const keep = true;",
            lessons_injected: ["LES-001"],
            started_at: startedAgoIso,
          },
          {
            id: "step-r0-code-2",
            run_id: "run-live-777",
            round_num: 0,
            kind: "coding",
            status: "passed",
            summary: "Continuation attempt completed feature",
            duration_ms: 35_000,
            output_excerpt: "",
            diff_excerpt: "",
            lessons_injected: ["LES-001"],
            started_at: startedAgoIso,
          },
          {
            id: "step-r0-path",
            run_id: "run-live-777",
            round_num: 0,
            kind: "path_check",
            status: "passed",
            summary: "2 files inside allowed_paths",
            duration_ms: 95,
            output_excerpt: "",
            diff_excerpt: "",
            lessons_injected: [],
          },
          {
            id: "step-r0-pr",
            run_id: "run-live-777",
            round_num: 0,
            kind: "pr_sync",
            status: "passed",
            summary: "Updated PR #77",
            duration_ms: 1200,
            output_excerpt: "",
            diff_excerpt: "",
            lessons_injected: [],
          },
          {
            id: "step-r0-rev",
            run_id: "run-live-777",
            round_num: 0,
            kind: "review",
            status: "failed",
            summary: "Round 0 review found 3 issues",
            duration_ms: 18_000,
            output_excerpt: "",
            diff_excerpt: "",
            lessons_injected: [],
          },
          {
            id: "step-r1-fix",
            run_id: "run-live-777",
            round_num: 1,
            kind: "autofix",
            status: "passed",
            summary: "Auto-fix addressed round 0 feedback",
            duration_ms: 48_000,
            output_excerpt: "",
            diff_excerpt: "",
            lessons_injected: ["LES-001"],
          },
          {
            id: "step-r1-rev",
            run_id: "run-live-777",
            round_num: 1,
            kind: "review",
            status: "failed",
            summary: "Round 1 review found lingering & escalated issues",
            duration_ms: 14_000,
            output_excerpt: "",
            diff_excerpt: "",
            lessons_injected: [],
          },
          {
            id: "step-r1-verify",
            run_id: "run-live-777",
            round_num: 1,
            kind: "verify",
            status: "running",
            summary: "Executing frontend verification build",
            duration_ms: 0,
            output_excerpt: "",
            diff_excerpt: "",
            lessons_injected: [],
            started_at: runningStepIso,
            finished_at: null,
          },
        ],
        findings: [
          {
            id: "find-r0-a",
            run_id: "run-live-777",
            round_num: 0,
            severity: "blocker",
            category: "correctness",
            file_path: "web/src/views/RunsView.tsx",
            line: 40,
            title: "Missing timer cleanup on unmount",
            detail: "Clear interval inside useEffect cleanup.",
            delta: "fixed",
            disposition: "active",
            disposition_reason: "",
            evidence_trace: "",
          },
          {
            id: "find-r0-b",
            run_id: "run-live-777",
            round_num: 0,
            severity: "major",
            category: "security",
            file_path: "web/src/views/RunsView.tsx",
            line: 88,
            title: "Unchecked external PR URL protocol",
            detail: "Validate http or https scheme.",
            delta: "open",
            disposition: "active",
            disposition_reason: "",
            evidence_trace: "",
          },
          {
            id: "find-r0-c",
            run_id: "run-live-777",
            round_num: 0,
            severity: "minor",
            category: "state",
            file_path: "web/src/utils/timeline.ts",
            line: 120,
            title: "Round collapse key leaks across runs",
            detail: "Namespace collapse map by run id.",
            delta: "open",
            disposition: "active",
            disposition_reason: "",
            evidence_trace: "",
          },
          {
            id: "find-r1-b",
            run_id: "run-live-777",
            round_num: 1,
            severity: "major",
            category: "security",
            file_path: "web/src/views/RunsView.tsx",
            line: 92,
            title: "External PR link still permits non-http protocol",
            detail: "Use isSafeHttpUrl helper.",
            origin_finding_id: "find-r0-b",
            delta: "recurred",
            disposition: "active",
            disposition_reason: "",
            evidence_trace: "",
          },
          {
            id: "find-r1-c",
            run_id: "run-live-777",
            round_num: 1,
            severity: "blocker",
            category: "state",
            file_path: "web/src/utils/timeline.ts",
            line: 124,
            title: "Round collapse key leaks across runs causing stale view",
            detail: "Escalated because switching runs hides active round.",
            origin_finding_id: "find-r0-c",
            delta: "escalated",
            previous_severity: "minor",
            disposition: "active",
            disposition_reason: "",
            evidence_trace: "",
          },
          {
            id: "find-r1-new",
            run_id: "run-live-777",
            round_num: 1,
            severity: "minor",
            category: "a11y",
            file_path: "web/src/views/RunsView.tsx",
            line: 155,
            title: "Missing aria-expanded on round toggle",
            detail: "Add aria-expanded attribute.",
            delta: "new",
            disposition: "active",
            disposition_reason: "",
            evidence_trace: "",
          },
          {
            id: "find-r1-refuted",
            run_id: "run-live-777",
            round_num: 1,
            severity: "minor",
            category: "correctness",
            file_path: "web/src/utils/timeline.ts",
            line: 12,
            title: "Refuted empty array crash claim",
            detail: "Verifier proved early return guards empty array.",
            original_severity: "blocker",
            delta: null,
            disposition: "refuted_by_verifier",
            disposition_reason: "Guarded by findings.length === 0 early return.",
            evidence_trace: "",
          },
        ],
      },
      "run-conv-200": { ...richRuns[1], steps: [], findings: [] },
      "run-merged-100": { ...richRuns[2], steps: [], findings: [] },
      "run-abort-050": { ...richRuns[3], steps: [], findings: [] },
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        let payload: unknown = {};
        if (url.pathname === "/api/projects") payload = [];
        else if (url.pathname === "/api/overview") payload = MOCK_OVERVIEW;
        else if (url.pathname === "/api/specs") payload = MOCK_SPECS_SUMMARY;
        else if (url.pathname === "/api/runs") payload = richRuns;
        else if (url.pathname.startsWith("/api/runs/")) {
          const id = decodeURIComponent(url.pathname.slice("/api/runs/".length));
          payload = richDetails[id] ?? richDetails["run-live-777"];
        } else if (url.pathname === "/api/harness") payload = MOCK_HARNESS;

        return {
          ok: true,
          status: 200,
          json: async () => payload,
        } as Response;
      }),
    );

    window.history.replaceState(null, "", "/?tab=runs&run=run-live-777");
    const { container } = render(<App />);

    // 1. Live execution monitor header renders human-readable durations (zero raw 4+ digit ms),
    //    clickable external PR link, stage latency waterfall, and live elapsed timer
    await waitFor(() => {
      expect(screen.getByTestId("stage-latency-waterfall")).toBeInTheDocument();
    });
    expect(container.textContent).not.toMatch(/\b\d{4,}ms\b/);

    const prLink = screen.getByRole("link", { name: /PR #77/i });
    expect(prLink).toHaveAttribute(
      "href",
      "https://github.com/org/repo/pull/77",
    );
    expect(screen.getByTestId("run-elapsed-timer").textContent).toMatch(
      /Live · 3m 2\ds/,
    );

    // 2. Round-grouped timeline: Round 0 preserves both chronological coding attempts,
    //    compacts path_check/pr_sync into single strip, and binds inline findings with deltas
    const round0 = container.querySelector('[data-round-card="0"]') as HTMLElement;
    const round1 = container.querySelector('[data-round-card="1"]') as HTMLElement;
    expect(round0).toBeTruthy();
    expect(round1).toBeTruthy();

    expect(
      within(round0).getByText("First coding attempt timed out with partial progress"),
    ).toBeInTheDocument();
    expect(
      within(round0).getByText("Continuation attempt completed feature"),
    ).toBeInTheDocument();

    const microStrip = within(round0).getByTestId("round-0-micro-strip");
    expect(within(microStrip).getByText("path_check")).toBeInTheDocument();
    expect(within(microStrip).getByText("pr_sync")).toBeInTheDocument();

    expect(within(round0).getByText("Fixed in next round")).toBeInTheDocument();
    expect(within(round1).getByText("Recurred")).toBeInTheDocument();
    expect(within(round1).getByText("Escalated")).toBeInTheDocument();
    expect(within(round1).getByText("New")).toBeInTheDocument();
    expect(within(round1).getByText("Refuted by Verifier")).toBeInTheDocument();

    // Expand refuted finding -> displays original_severity and disposition_reason
    fireEvent.click(
      within(round1).getByRole("button", {
        name: /Refuted empty array crash claim/i,
      }),
    );
    expect(
      within(round1).getByText("Guarded by findings.length === 0 early return."),
    ).toBeInTheDocument();
    expect(within(round1).getByText("Original severity:")).toBeInTheDocument();

    // 3. Toggle "Unresolved / Recurred only" hides Fixed and Refuted findings while keeping active deltas
    fireEvent.click(screen.getByLabelText("Unresolved / Recurred only"));
    expect(
      within(round0).queryByText("Missing timer cleanup on unmount"),
    ).not.toBeInTheDocument();
    expect(
      within(round1).queryByText("Refuted empty array crash claim"),
    ).not.toBeInTheDocument();
    expect(
      within(round1).getByText("External PR link still permits non-http protocol"),
    ).toBeInTheDocument();
    expect(
      within(round1).getByText(
        "Round collapse key leaks across runs causing stale view",
      ),
    ).toBeInTheDocument();

    // 4. Switch to Changed Files (2) sub-tab
    fireEvent.click(screen.getByRole("tab", { name: "Changed Files (2)" }));
    const filesPanel = screen.getByTestId("changed-files-panel");
    expect(
      within(filesPanel).getByText("web/src/views/RunsView.tsx"),
    ).toBeInTheDocument();
    expect(
      within(filesPanel).getByText("web/src/utils/timeline.ts"),
    ).toBeInTheDocument();

    // 5. Run sidebar phase filtering and search across id/spec/branch/#PR
    const sidebar = screen.getByRole("complementary");
    const phaseGroup = within(sidebar).getByRole("group", {
      name: "Filter runs by phase",
    });

    fireEvent.click(within(phaseGroup).getByRole("button", { name: "Merged" }));
    expect(within(sidebar).getByText("run-merged-100")).toBeInTheDocument();
    expect(within(sidebar).queryByText("run-abort-050")).not.toBeInTheDocument();

    fireEvent.click(within(phaseGroup).getByRole("button", { name: "Aborted" }));
    expect(within(sidebar).getByText("run-abort-050")).toBeInTheDocument();
    expect(
      within(sidebar).queryByText("run-merged-100"),
    ).not.toBeInTheDocument();

    fireEvent.click(within(phaseGroup).getByRole("button", { name: "All" }));
    const runSearch = within(sidebar).getByLabelText("Search runs");
    fireEvent.change(runSearch, { target: { value: "#200" } });
    expect(within(sidebar).getByText("run-conv-200")).toBeInTheDocument();
    expect(within(sidebar).queryByText("run-live-777")).not.toBeInTheDocument();

    fireEvent.change(runSearch, { target: { value: "release/1.2" } });
    expect(within(sidebar).getByText("run-conv-200")).toBeInTheDocument();
  });

  it("ticks elapsed duration every second for active runs and running timeline steps", async () => {
    vi.useFakeTimers();
    const baseTime = Date.parse("2026-12-21T12:01:00Z");
    vi.setSystemTime(baseTime);

    const liveRun = {
      ...MOCK_RUNS[0],
      id: "run-tick-001",
      spec_id: "FEAT-003",
      phase: "verifying",
      coding_ms: 15_000,
      review_ms: 10_000,
      autofix_ms: 0,
      verify_ms: 0,
      started_at: "2026-12-21T12:00:20Z",
      finished_at: null,
    };

    const liveDetail = {
      ...liveRun,
      steps: [
        {
          id: "step-tick-verify",
          run_id: "run-tick-001",
          round_num: 0,
          kind: "verify",
          status: "running",
          summary: "Running live verification",
          duration_ms: 0,
          output_excerpt: "",
          diff_excerpt: "",
          lessons_injected: [],
          started_at: "2026-12-21T12:00:50Z",
          finished_at: null,
        },
      ],
      findings: [],
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        let payload: unknown = {};
        if (url.pathname === "/api/projects") payload = [];
        else if (url.pathname === "/api/overview") payload = MOCK_OVERVIEW;
        else if (url.pathname === "/api/specs") payload = MOCK_SPECS_SUMMARY;
        else if (url.pathname === "/api/runs") payload = [liveRun];
        else if (url.pathname.startsWith("/api/runs/")) payload = liveDetail;
        else if (url.pathname === "/api/harness") payload = MOCK_HARNESS;
        return {
          ok: true,
          status: 200,
          json: async () => payload,
        } as Response;
      }),
    );

    window.history.replaceState(null, "", "/?tab=runs&run=run-tick-001");
    render(<App />);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.getByTestId("run-elapsed-timer").textContent).toContain(
      "Live · 40s",
    );
    expect(screen.getAllByText("10s").length).toBeGreaterThanOrEqual(2);

    await act(async () => {
      vi.advanceTimersByTime(5_000);
    });

    expect(screen.getByTestId("run-elapsed-timer").textContent).toContain(
      "Live · 45s",
    );
    expect(screen.getAllByText("15s").length).toBeGreaterThanOrEqual(2);
  });

  it("upgrades Harness view with unresolved risk scope toggle, 4-state KPIs, human-readable 4-stage latencies, collapsible Failure Clusters, and searchable Lessons with source_run_id jump", async () => {
    const richHarness = {
      telemetry: {
        total_runs: 10,
        merged_runs: 5,
        active_runs: 2,
        needs_human_runs: 2,
        aborted_runs: 1,
        first_pass_review_rate: 0.7,
        avg_autofix_rounds: 0.8,
        human_intervention_rate: 0.2,
        findings_refuted_count: 4,
        false_positive_filter_rate: 0.25,
        coding_latency: { p50_ms: 95_000, p95_ms: 215_000 },
        review_latency: { p50_ms: 42_000, p95_ms: 88_000 },
        autofix_latency: { p50_ms: 65_000, p95_ms: 140_000 },
        verify_latency: { p50_ms: 30_000, p95_ms: 75_000 },
      },
      clusters: [
        {
          cluster_key: "gate:path_boundary_violation",
          category: "boundary",
          count: 3,
          affected_specs: ["REFACTOR-001"],
          sample_title: "Unauthorized edit to protected tests/",
          sample_reason:
            "Detailed diagnostic paragraph explaining why protected_paths blocked tests/test_core.py during round 0 execution.",
        },
        {
          cluster_key: "review:correctness",
          category: "correctness",
          count: 2,
          affected_specs: ["FEAT-001"],
          sample_title: "",
          sample_reason:
            "First concise fallback sentence. Second verbose paragraph sentence that should remain collapsed until expanded.",
        },
      ],
      suggestions: MOCK_HARNESS.suggestions,
      lessons: MOCK_HARNESS.lessons,
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        let payload: unknown = {};
        if (url.pathname === "/api/projects") payload = [];
        else if (url.pathname === "/api/overview") payload = MOCK_OVERVIEW;
        else if (url.pathname === "/api/specs") payload = MOCK_SPECS_SUMMARY;
        else if (url.pathname === "/api/runs") payload = MOCK_RUNS;
        else if (url.pathname.startsWith("/api/runs/")) {
          const id = decodeURIComponent(url.pathname.slice("/api/runs/".length));
          payload = MOCK_RUN_DETAILS[id] ?? MOCK_RUN_DETAILS["run-001"];
        } else if (url.pathname === "/api/harness") payload = richHarness;

        return {
          ok: true,
          status: 200,
          json: async () => payload,
        } as Response;
      }),
    );

    window.history.replaceState(null, "", "/?tab=harness");
    const { container } = render(<App />);

    // 1. Complete 4-state Total Runs, False-Positive Filter KPI, and 4-stage human-readable latencies (zero raw 4+ digit ms)
    await waitFor(() => {
      expect(
        screen.getByText("5 merged · 2 active · 2 paused · 1 aborted"),
      ).toBeInTheDocument();
    });
    expect(container.textContent).not.toMatch(/\b\d{4,}ms\b/);
    expect(screen.getByText("False-Positive Filter")).toBeInTheDocument();
    expect(screen.getByText("25%")).toBeInTheDocument();
    expect(screen.getByText("4 refuted findings")).toBeInTheDocument();

    expect(screen.getByText("1m 35s / 3m 35s")).toBeInTheDocument();
    expect(screen.getByText("42s / 1m 28s")).toBeInTheDocument();
    expect(screen.getByText("1m 05s / 2m 20s")).toBeInTheDocument();
    expect(screen.getByText("30s / 1m 15s")).toBeInTheDocument();

    // 2. Unresolved Risks Only default ON hides resolved SUG-002; Include Resolved History reveals it
    expect(
      screen.getByText("Activate pending candidate lesson"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Resolved advisory item"),
    ).not.toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Include Resolved History" }),
    );
    expect(screen.getByText("Resolved advisory item")).toBeInTheDocument();
    expect(screen.getByText("Resolved")).toBeInTheDocument();

    // 3. Collapsible Failure Clusters: 1-line summary by default, full sample_reason on click
    expect(
      screen.getByText("Unauthorized edit to protected tests/"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Detailed diagnostic paragraph explaining/i),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("First concise fallback sentence."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Second verbose paragraph sentence/i),
    ).not.toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: /gate:path_boundary_violation/i }),
    );
    expect(
      screen.getByText(/Detailed diagnostic paragraph explaining/i),
    ).toBeInTheDocument();

    // 4. Searchable Lessons catalog (by path_globs / cue / title) and source_run_id jump -> Runs
    const lessonSearch = screen.getByLabelText("Search lessons");
    fireEvent.change(lessonSearch, { target: { value: "cursor" } });
    expect(screen.getByText("LES-002")).toBeInTheDocument();
    expect(screen.queryByText("LES-001")).not.toBeInTheDocument();

    fireEvent.change(lessonSearch, { target: { value: "forgecruise/api/**" } });
    expect(screen.getByText("LES-001")).toBeInTheDocument();
    expect(screen.queryByText("LES-002")).not.toBeInTheDocument();

    fireEvent.change(lessonSearch, { target: { value: "" } });
    const jumpRunBtn = screen.getByRole("button", {
      name: "Open source run run-001",
    });
    fireEvent.click(jumpRunBtn);

    await waitFor(() => {
      expect(window.location.search).toContain("tab=runs");
      expect(window.location.search).toContain("run=run-001");
      expect(
        screen.getByText("Applied initial worktree changes"),
      ).toBeInTheDocument();
    });
  });

  it("threads OverviewResponse boundary policy modes from App into HarnessView", async () => {
    window.history.replaceState(null, "", "/?tab=harness");
    render(<App />);

    const policyStrip = await screen.findByTestId("harness-policy-badges");
    expect(
      within(policyStrip).getByText("allowed_paths_mode: advisory"),
    ).toBeInTheDocument();
    expect(
      within(policyStrip).getByText("test_integrity_mode: audit"),
    ).toBeInTheDocument();
  });

  it("surfaces local incident recovery vs resolution, unmeasured effort, safe excerpt previews, and scoped latest_evidence drill-down into RunsView with strictly GET-only requests", async () => {
    const incidentRuns = [
      {
        ...MOCK_RUNS[1],
        id: "run-shared-42",
        project_id: "proj-alpha",
        spec_id: "FIX-100",
        phase: "merged",
      },
      {
        ...MOCK_RUNS[1],
        id: "run-shared-42",
        project_id: "proj-beta",
        spec_id: "FIX-200",
        phase: "needs_human",
        status_reason: "Verification command exited 1 on proj-beta",
      },
    ];

    const incidentHarness = {
      telemetry: {
        ...MOCK_HARNESS.telemetry,
        active_runs: 0,
        findings_refuted_count: 0,
        false_positive_filter_rate: 0,
      },
      clusters: [
        {
          cluster_key: "step:verify:verify_failed",
          project_id: "proj-beta",
          category: "verification",
          count: 4,
          occurrence_count: 5,
          affected_attempts: 3,
          affected_deliveries: 3,
          merged_deliveries: 2,
          measured_ms: 95_000,
          measured_count: 2,
          affected_specs: ["FIX-200"],
          sample_title: "pytest failed in verify stage",
          sample_reason:
            "Local verify step returned exit code 1 across 3 delivery attempts.",
          latest_evidence: [
            {
              project_id: "proj-beta",
              spec_id: "FIX-200",
              run_id: "run-shared-42",
              step_id: "step-verify-1",
              step_kind: "verify",
              outcome_code: "verify_failed",
              round_num: 1,
              summary: "pytest exited 1 on auth guard",
              excerpt:
                "FAILED tests/test_auth.py::test_token <script>alert(1)</script><img src=x onerror=alert(2)>",
              duration_ms: 42_000,
              duration_measured: true,
              occurred_at: "2026-12-26T07:00:00Z",
            },
          ],
        },
        {
          cluster_key: "gate:circuit_breaker:unknown",
          project_id: null,
          category: "unknown",
          count: 1,
          occurrence_count: 1,
          affected_attempts: 1,
          affected_deliveries: 0,
          merged_deliveries: 0,
          measured_ms: 0,
          measured_count: 0,
          affected_specs: ["FIX-201"],
          sample_title: "Legacy circuit breaker without duration",
          sample_reason: "No measured duration was recorded for this step.",
          latest_evidence: [
            {
              project_id: null,
              spec_id: "FIX-201",
              run_id: "run-unmeasured-9",
              step_id: "step-legacy-0",
              step_kind: "coding",
              outcome_code: "timeout",
              round_num: 0,
              summary: "Timed out before duration measurement",
              excerpt: "",
              duration_ms: 0,
              duration_measured: false,
              occurred_at: null,
            },
          ],
        },
      ],
      suggestions: [],
      lessons: [],
    };

    const recordedRequests: Array<{ method: string; url: string }> = [];
    const fetchMock = vi.fn(
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://localhost");
        recordedRequests.push({
          method: (init?.method ?? "GET").toUpperCase(),
          url: url.pathname + url.search,
        });

        let payload: unknown = {};
        if (url.pathname === "/api/projects") {
          payload = [
            {
              project_id: "proj-alpha",
              project_name: "proj-alpha",
              default_branch: "main",
              host: "github",
              runner: "codex",
              specs_count: 1,
              active_runs_count: 0,
              needs_you_count: 0,
            },
            {
              project_id: "proj-beta",
              project_name: "proj-beta",
              default_branch: "main",
              host: "github",
              runner: "codex",
              specs_count: 1,
              active_runs_count: 0,
              needs_you_count: 1,
            },
          ];
        } else if (url.pathname === "/api/overview") {
          payload = { ...MOCK_OVERVIEW, workspace_mode: "multi_project" };
        } else if (url.pathname === "/api/specs") {
          payload = [];
        } else if (url.pathname === "/api/runs") {
          payload = incidentRuns;
        } else if (url.pathname === "/api/runs/run-shared-42") {
          const proj = url.searchParams.get("project");
          payload = {
            ...(proj === "proj-beta" ? incidentRuns[1] : incidentRuns[0]),
            steps: [
              {
                id: "step-verify-1",
                run_id: "run-shared-42",
                round_num: 1,
                kind: "verify",
                status: "failed",
                summary:
                  proj === "proj-beta"
                    ? "Scoped proj-beta failing verify step"
                    : "Wrong proj-alpha step",
                duration_ms: 42_000,
                duration_measured: true,
                outcome_code: "verify_failed",
                output_excerpt: "AssertionError in proj-beta",
                diff_excerpt: "",
                lessons_injected: [],
              },
            ],
            findings: [],
          };
        } else if (url.pathname === "/api/harness") {
          payload = incidentHarness;
        }

        return {
          ok: true,
          status: 200,
          json: async () => payload,
        } as Response;
      },
    );
    vi.stubGlobal("fetch", fetchMock);

    window.history.replaceState(null, "", "/?tab=harness");
    const { container } = render(<App />);

    // Strictly 3 primary console views (Specs / Runs / Harness) — zero 4th view
    const nav = screen.getByRole("navigation", {
      name: "Primary console views",
    });
    expect(within(nav).getAllByRole("button")).toHaveLength(3);

    // 1. Recovery counts vs. underlying defect resolution + measured effort with sample count
    const verifyCluster = await waitFor(() => {
      const el = container.querySelector(
        '[data-failure-cluster="step:verify:verify_failed"]',
      ) as HTMLElement | null;
      expect(el).not.toBeNull();
      return el!;
    });

    expect(
      within(verifyCluster).getByText("Later merged: 2/3 deliveries (67%)"),
    ).toBeInTheDocument();
    expect(
      within(verifyCluster).getByText(
        /Later delivery merge tracks recovery only/i,
      ),
    ).toBeInTheDocument();
    expect(
      within(verifyCluster).getByText("Effort: 1m 35s (2 measured steps)"),
    ).toBeInTheDocument();
    expect(within(verifyCluster).getByText("3 attempts")).toBeInTheDocument();
    expect(
      within(verifyCluster).getByText("5 occurrences"),
    ).toBeInTheDocument();

    // 2. Redacted excerpt preview renders safely as React text (zero raw HTML injection)
    const excerptNode = verifyCluster.querySelector(
      '[data-evidence-excerpt="run-shared-42"]',
    ) as HTMLElement;
    expect(excerptNode).not.toBeNull();
    expect(excerptNode.textContent).toContain("<script>alert(1)</script>");
    expect(excerptNode.querySelector("script")).toBeNull();
    expect(excerptNode.querySelector("img")).toBeNull();

    // 3. Unmeasured cluster (measured_count == 0, affected_deliveries == 0):
    // omits recovery percentage/counts and displays "Unmeasured" instead of misleading "0s"
    const unmeasuredCluster = container.querySelector(
      '[data-failure-cluster="gate:circuit_breaker:unknown"]',
    ) as HTMLElement;
    expect(unmeasuredCluster).not.toBeNull();
    expect(
      unmeasuredCluster.querySelector("[data-cluster-recovery]"),
    ).toBeNull();
    expect(within(unmeasuredCluster).queryByText(/%/)).not.toBeInTheDocument();
    expect(
      within(unmeasuredCluster).getByText("Effort: Unmeasured"),
    ).toBeInTheDocument();
    expect(within(unmeasuredCluster).queryByText("0s")).not.toBeInTheDocument();
    expect(
      within(unmeasuredCluster).getByText("Unmeasured"),
    ).toBeInTheDocument();

    // 4. Scoped latest_evidence drill-down jumps into RunsView preserving project_id="proj-beta"
    fireEvent.click(
      within(verifyCluster).getByRole("button", {
        name: "Inspect failing attempt run-shared-42",
      }),
    );

    await waitFor(() => {
      expect(window.location.search).toContain("tab=runs");
      expect(window.location.search).toContain("run=run-shared-42");
      expect(
        screen.getByText("Scoped proj-beta failing verify step"),
      ).toBeInTheDocument();
    });

    expect(recordedRequests).toContainEqual({
      method: "GET",
      url: "/api/runs/run-shared-42?project=proj-beta",
    });

    // 5. Strictly GET-only transport across every request
    expect(recordedRequests.length).toBeGreaterThan(0);
    for (const req of recordedRequests) {
      expect(req.method).toBe("GET");
    }
  });

  it("clears selectedRun when switching the Owner filter so RunsView never keeps an out-of-scope owner's run pinned", async () => {
    const multiProjects = [
      {
        project_id: "alpha",
        project_name: "alpha",
        default_branch: "main",
        host: "github",
        runner: "codex",
        specs_count: 1,
        active_runs_count: 0,
        needs_you_count: 0,
      },
      {
        project_id: "beta",
        project_name: "beta",
        default_branch: "main",
        host: "github",
        runner: "codex",
        specs_count: 1,
        active_runs_count: 0,
        needs_you_count: 0,
      },
    ];

    const ownerSpecs = [
      {
        ...MOCK_SPECS_SUMMARY[0],
        id: "FIX-ALICE",
        project_id: "alpha",
        owner: "alice",
      },
      {
        ...MOCK_SPECS_SUMMARY[1],
        id: "FIX-BOB",
        project_id: "beta",
        owner: "bob",
      },
    ];

    const aliceRun = {
      ...MOCK_RUNS[0],
      id: "run-alice",
      project_id: "alpha",
      spec_id: "FIX-ALICE",
      phase: "needs_human",
    };
    const bobRun = {
      ...MOCK_RUNS[1],
      id: "run-bob",
      project_id: "beta",
      spec_id: "FIX-BOB",
      phase: "merged",
    };

    const runDetailRequests: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        const owner = url.searchParams.get("owner");
        let payload: unknown = {};
        if (url.pathname === "/api/projects") {
          payload = multiProjects;
        } else if (url.pathname === "/api/overview") {
          payload = { ...MOCK_OVERVIEW, workspace_mode: "multi_project" };
        } else if (url.pathname === "/api/specs") {
          payload = owner
            ? ownerSpecs.filter((s) => s.owner === owner)
            : ownerSpecs;
        } else if (url.pathname === "/api/runs") {
          if (owner === "alice") payload = [aliceRun];
          else if (owner === "bob") payload = [bobRun];
          else payload = [aliceRun, bobRun];
        } else if (url.pathname === "/api/runs/run-alice") {
          runDetailRequests.push(url.pathname + url.search);
          payload = {
            ...aliceRun,
            steps: [
              {
                id: "step-alice-1",
                run_id: "run-alice",
                round_num: 0,
                kind: "verify",
                status: "failed",
                summary: "Alice failing verification step",
                duration_ms: 1000,
                output_excerpt: "",
                diff_excerpt: "",
                lessons_injected: [],
              },
            ],
            findings: [],
          };
        } else if (url.pathname === "/api/runs/run-bob") {
          runDetailRequests.push(url.pathname + url.search);
          payload = {
            ...bobRun,
            steps: [
              {
                id: "step-bob-1",
                run_id: "run-bob",
                round_num: 0,
                kind: "coding",
                status: "passed",
                summary: "Bob completed coding step",
                duration_ms: 2000,
                output_excerpt: "",
                diff_excerpt: "",
                lessons_injected: [],
              },
            ],
            findings: [],
          };
        } else if (url.pathname === "/api/harness") {
          payload = MOCK_HARNESS;
        }
        return {
          ok: true,
          status: 200,
          json: async () => payload,
        } as Response;
      }),
    );

    window.history.replaceState(null, "", "/?tab=runs");
    render(<App />);

    // Explicitly click Alice's run in the sidebar so selectedRun is populated
    const aliceSidebarBtn = await screen.findByRole("button", {
      name: /run-alice/i,
    });
    fireEvent.click(aliceSidebarBtn);

    await waitFor(() => {
      expect(window.location.search).toContain("run=run-alice");
      expect(
        screen.getByText("Alice failing verification step"),
      ).toBeInTheDocument();
    });

    runDetailRequests.length = 0;

    // Switch top-header Owner filter to @bob
    const ownerSelect = screen.getByLabelText("Filter by owner");
    fireEvent.change(ownerSelect, { target: { value: "bob" } });

    await waitFor(() => {
      expect(window.location.search).toContain("owner=bob");
      expect(window.location.search).not.toContain("run=run-alice");
      expect(
        screen.getByText("Bob completed coding step"),
      ).toBeInTheDocument();
    });

    expect(
      screen.queryByText("Alice failing verification step"),
    ).not.toBeInTheDocument();
    expect(runDetailRequests).toContain("/api/runs/run-bob?project=beta");
    expect(runDetailRequests).not.toContain("/api/runs/run-alice?project=alpha");
  });

  it("renders RunDetail instead of hanging on Loading for an unscoped out-of-list selectedRunId in multi-project All Projects mode", async () => {
    const listedRun = {
      ...MOCK_RUNS[0],
      id: "run-listed-1",
      project_id: "proj-beta",
      spec_id: "FIX-200",
      phase: "merged",
    };

    const unscopedEvidenceHarness = {
      ...MOCK_HARNESS,
      clusters: [
        {
          cluster_key: "step:coding:timeout",
          project_id: null,
          category: "coding",
          count: 1,
          occurrence_count: 1,
          affected_attempts: 1,
          affected_deliveries: 1,
          merged_deliveries: 0,
          measured_ms: 0,
          measured_count: 0,
          affected_specs: ["FIX-OLD"],
          sample_title: "Unscoped historical timeout",
          sample_reason: "Run is not present in the current runs sidebar list.",
          latest_evidence: [
            {
              project_id: null,
              spec_id: "FIX-OLD",
              run_id: "run-unlisted-99",
              step_id: "step-old-1",
              step_kind: "coding",
              outcome_code: "timeout",
              round_num: 0,
              summary: "Historical coding attempt timed out",
              excerpt: "Timed out after 600s",
              duration_ms: 0,
              duration_measured: false,
              occurred_at: "2026-12-20T00:00:00Z",
            },
          ],
        },
      ],
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        let payload: unknown = {};
        if (url.pathname === "/api/projects") {
          payload = [
            {
              project_id: "proj-alpha",
              project_name: "proj-alpha",
              default_branch: "main",
              host: "github",
              runner: "codex",
              specs_count: 1,
              active_runs_count: 0,
              needs_you_count: 0,
            },
            {
              project_id: "proj-beta",
              project_name: "proj-beta",
              default_branch: "main",
              host: "github",
              runner: "codex",
              specs_count: 1,
              active_runs_count: 0,
              needs_you_count: 0,
            },
          ];
        } else if (url.pathname === "/api/overview") {
          payload = { ...MOCK_OVERVIEW, workspace_mode: "multi_project" };
        } else if (url.pathname === "/api/specs") {
          payload = [];
        } else if (url.pathname === "/api/runs") {
          payload = [listedRun];
        } else if (url.pathname === "/api/runs/run-unlisted-99") {
          // Multi-project backend resolves the unscoped GET /api/runs/<id> and tags project_id
          payload = {
            ...MOCK_RUNS[1],
            id: "run-unlisted-99",
            project_id: "proj-alpha",
            spec_id: "FIX-OLD",
            phase: "needs_human",
            steps: [
              {
                id: "step-old-1",
                run_id: "run-unlisted-99",
                round_num: 0,
                kind: "coding",
                status: "failed",
                summary: "Resolved unscoped multi-project detail step",
                duration_ms: 0,
                duration_measured: false,
                outcome_code: "timeout",
                output_excerpt: "Timed out after 600s",
                diff_excerpt: "",
                lessons_injected: [],
              },
            ],
            findings: [],
          };
        } else if (url.pathname === "/api/harness") {
          payload = unscopedEvidenceHarness;
        }
        return {
          ok: true,
          status: 200,
          json: async () => payload,
        } as Response;
      }),
    );

    window.history.replaceState(null, "", "/?tab=harness");
    render(<App />);

    const inspectBtn = await screen.findByRole("button", {
      name: "Inspect failing attempt run-unlisted-99",
    });
    fireEvent.click(inspectBtn);

    await waitFor(() => {
      expect(window.location.search).toContain("tab=runs");
      expect(window.location.search).toContain("run=run-unlisted-99");
      expect(
        screen.getByText("Resolved unscoped multi-project detail step"),
      ).toBeInTheDocument();
    });

    expect(
      screen.queryByText("Loading run details..."),
    ).not.toBeInTheDocument();
  });

  it("renders spike badge styling and filters spike specs in SpecsView", async () => {
    const spikeSpec = {
      id: "SPIKE-001",
      slug: "explore-branch-policies",
      title: "Timeboxed spike for branch policy evaluation",
      kind: "spike",
      status: "needs_human",
      target_branch: "main",
      depends_on: [],
      merge_after: [],
      pending_merge_after: [],
      backport_targets: [],
      backport_of: null,
      owner: "alice",
      reviewers: [],
      dispatch_mode: "any",
      spec_review: false,
      spec_approved: false,
      allowed_paths: ["forgecruise/"],
      authorized_protected_paths: [],
      verify_cmd: null,
      body_markdown: "",
      file_path: "specs/active/SPIKE-001-explore-branch-policies/spec.md",
      archived: false,
      dependents: [],
      unmet_dependencies: [],
      active_gate: "awaiting_pr_approval",
      gate_reason:
        "Non-mergeable SPIKE SPIKE-001 passed verification and 0-lessons review.",
      suggested_cli: "forgecruise spec convert SPIKE-001 --to feat",
      latest_run_id: "run-spike-1",
      latest_run_phase: "needs_human",
      latest_run_started_at: "2026-12-28T08:00:00Z",
      runs_count: 1,
      autofix_round: 0,
      pr_number: 42,
      pr_url: "https://github.com/org/repo/pull/42",
      landed_on_default_branch: false,
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), window.location.origin);
        let payload: unknown = [];
        if (url.pathname === "/api/overview") {
          payload = { ...MOCK_OVERVIEW, needs_you_count: 1 };
        } else if (url.pathname === "/api/specs") {
          payload = [...MOCK_SPECS_SUMMARY, spikeSpec];
        } else if (url.pathname === "/api/runs") {
          payload = MOCK_RUNS;
        } else if (url.pathname === "/api/harness") {
          payload = MOCK_HARNESS;
        }
        return { ok: true, status: 200, json: async () => payload } as Response;
      }),
    );

    window.history.replaceState(null, "", "/?tab=specs");
    render(<App />);

    const kindGroup = await screen.findByRole("group", {
      name: "Filter by kind",
    });
    const spikeFilterBtn = within(kindGroup).getByRole("button", {
      name: "spike",
    });
    fireEvent.click(spikeFilterBtn);

    await waitFor(() => {
      expect(
        screen.getAllByText("Timeboxed spike for branch policy evaluation")
          .length,
      ).toBeGreaterThan(0);
    });
    const table = screen.getByRole("table");
    expect(within(table).getByText("SPIKE-001")).toBeInTheDocument();
    expect(within(table).queryByText("FEAT-002")).not.toBeInTheDocument();
    const spikeBadge = within(table).getByText("spike");
    expect(spikeBadge.className).toContain("fc-pill-blue");
  });

  it("renders deprecated lesson filter and read-only health badges in Harness view without adding a fourth view", async () => {
    const harnessWithHealth = {
      ...MOCK_HARNESS,
      lessons: [
        ...MOCK_HARNESS.lessons,
        {
          id: "LES-003",
          title: "Shadow-retiring legacy rule",
          status: "deprecated",
          applies_to_kinds: ["fix"],
          path_globs: ["app/**"],
          cue: "Legacy path",
          guidance: "Prefer new pattern.",
          counterexample: "",
          source_run_id: null,
          created_at: "2026-12-20T00:00:00Z",
          deprecated_at: "2026-12-22T00:00:00Z",
        },
      ],
      lesson_health: [
        {
          lesson_id: "LES-001",
          status: "active",
          attribution_mode: "anchored",
          evidence_scope: "project",
          inject_runs_count: 6,
          reviewed_inject_runs_count: 6,
          reviewed_without_recurrence_count: 6,
          recurrence_runs_count: 0,
          recurrence_rate: 0,
          post_deprecate_runs_count: 0,
          prompt_bytes: 195,
          flags: ["graduation_ready"],
        },
        {
          lesson_id: "LES-003",
          status: "deprecated",
          attribution_mode: "anchored",
          evidence_scope: "project",
          inject_runs_count: 2,
          reviewed_inject_runs_count: 2,
          post_deprecate_runs_count: 5,
          post_deprecate_recurrences: 0,
          prompt_bytes: 140,
          flags: ["deprecated_safe_to_archive"],
        },
      ],
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), window.location.origin);
        let payload: unknown = [];
        if (url.pathname === "/api/overview") {
          payload = MOCK_OVERVIEW;
        } else if (url.pathname === "/api/specs") {
          payload = MOCK_SPECS_SUMMARY;
        } else if (url.pathname === "/api/runs") {
          payload = MOCK_RUNS;
        } else if (url.pathname === "/api/harness") {
          payload = harnessWithHealth;
        }
        return { ok: true, status: 200, json: async () => payload } as Response;
      }),
    );

    window.history.replaceState(null, "", "/?tab=harness");
    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("Injected 6x")).toBeInTheDocument();
    });
    expect(screen.getByText("Graduation Ready")).toBeInTheDocument();
    expect(screen.getByText("Safe to Archive")).toBeInTheDocument();
    expect(screen.getByText("forgecruise lesson archive LES-003")).toBeInTheDocument();

    // Still strictly three top-level navigation views (Specs, Runs, Harness)
    const primaryNav = screen.getByRole("navigation", {
      name: "Primary console views",
    });
    const navButtons = within(primaryNav).getAllByRole("button");
    expect(navButtons).toHaveLength(3);
    expect(navButtons[0].textContent).toContain("Specs");
    expect(navButtons[1].textContent).toContain("Runs");
    expect(navButtons[2].textContent).toContain("Harness");

    const filterGroup = screen.getByRole("group", { name: "Filter lessons" });
    fireEvent.click(within(filterGroup).getByRole("button", { name: "deprecated" }));
    expect(screen.getByText("Shadow-retiring legacy rule")).toBeInTheDocument();
    expect(
      screen.queryByText("Keep FastAPI routes strictly read-only"),
    ).not.toBeInTheDocument();
  });

  it("renders canonical pause_digest with --expected-pause-digest (pre-PR & post-PR), Held callouts, and Verify Profile Escalated badges in SpecsView and SpecDrawer", async () => {
    const prePrDigest = `sha256:${"a".repeat(64)}`;
    const postPrDigest = `sha256:${"b".repeat(64)}`;
    const preSha = "1".repeat(40);
    const postSha = "2".repeat(40);

    const controlSpecs = [
      {
        ...MOCK_SPECS_SUMMARY[0],
        id: "FEAT-080-PRE",
        title: "Pre-PR boundary pause with digest",
        status: "needs_human",
        active_gate: "path_boundary_violation",
        needs_you: true,
        pr_number: null,
        pr_url: null,
        gate_reason: "Outside allowed_paths before PR creation.",
        suggested_cli: `forgecruise run approve-boundary FEAT-080-PRE --run-id run-pre --sha ${preSha}`,
        boundary_pause: {
          run_id: "run-pre",
          head_sha: preSha,
          executor_host: "local-box",
          remote_owned: false,
          waivable: true,
          nonwaivable_reasons: [],
          offending_paths: ["extra/pre.py"],
          offending_count: 1,
          has_active_approval: false,
          pause_digest: prePrDigest,
        },
        held: false,
        hold_reason: null,
        held_by: null,
        forced_verify_profile: null,
      },
      {
        ...MOCK_SPECS_SUMMARY[0],
        id: "FEAT-080-POST",
        project_id: "alpha",
        title: "Post-PR boundary pause held with escalated profile",
        status: "needs_human",
        active_gate: "path_boundary_violation",
        needs_you: true,
        pr_number: 42,
        pr_url: "https://github.com/org/repo/pull/42",
        gate_reason: "Outside allowed_paths after PR creation.",
        suggested_cli: `forgecruise run approve-boundary FEAT-080-POST --run-id run-post --sha ${postSha} --project alpha`,
        boundary_pause: {
          run_id: "run-post",
          head_sha: postSha,
          executor_host: "local-box",
          remote_owned: false,
          waivable: true,
          nonwaivable_reasons: [],
          offending_paths: ["extra/post.py"],
          offending_count: 1,
          has_active_approval: false,
          pause_digest: postPrDigest,
        },
        held: true,
        hold_reason: "Release freeze window active",
        held_by: "alice",
        forced_verify_profile: "full-suite",
      },
      {
        ...MOCK_SPECS_SUMMARY[2],
        id: "FEAT-080-READY",
        title: "Ready spec with standalone hold and escalated profile",
        status: "ready",
        active_gate: null,
        needs_you: false,
        held: true,
        hold_reason: "Awaiting DB migration sign-off",
        held_by: "bob",
        forced_verify_profile: "audit-strict",
      },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), window.location.origin);
        let payload: unknown = [];
        if (url.pathname === "/api/overview") {
          payload = { ...MOCK_OVERVIEW, needs_you_count: 2 };
        } else if (url.pathname === "/api/specs") {
          payload = controlSpecs;
        } else if (url.pathname.startsWith("/api/specs/")) {
          const id = decodeURIComponent(url.pathname.slice("/api/specs/".length));
          const found = controlSpecs.find((s) => s.id === id);
          payload = found ? { ...found, body_markdown: `## Goal\nSpec ${id}` } : {};
        } else if (url.pathname === "/api/runs") {
          payload = [];
        } else if (url.pathname === "/api/harness") {
          payload = MOCK_HARNESS;
        }
        return { ok: true, status: 200, json: async () => payload } as Response;
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(
        screen.getAllByText("Pre-PR boundary pause with digest").length,
      ).toBeGreaterThanOrEqual(1);
    });

    const needsYouSection = screen.getByRole("region", {
      name: "Needs You gates",
    });

    // Both pre-PR and post-PR pause_digest values and --expected-pause-digest CLI callouts appear in SpecsView
    expect(within(needsYouSection).getByText(prePrDigest)).toBeInTheDocument();
    expect(within(needsYouSection).getByText(postPrDigest)).toBeInTheDocument();
    expect(
      within(needsYouSection).getByText(
        `forgecruise run approve-boundary FEAT-080-PRE --run-id run-pre --sha ${preSha} --expected-pause-digest ${prePrDigest}`,
      ),
    ).toBeInTheDocument();
    expect(
      within(needsYouSection).getByText(
        `forgecruise run approve-boundary FEAT-080-POST --run-id run-post --sha ${postSha} --project alpha --expected-pause-digest ${postPrDigest}`,
      ),
    ).toBeInTheDocument();

    // Held badges, reasons, unhold CLIs, and Verify Profile Escalated badges appear in Needs You and standalone controls
    expect(
      within(needsYouSection).getByText("Release freeze window active"),
    ).toBeInTheDocument();
    expect(
      within(needsYouSection).getByText(
        "forgecruise run unhold FEAT-080-POST --project alpha",
      ),
    ).toBeInTheDocument();
    expect(
      within(needsYouSection).getByText("Verify Profile Escalated · full-suite"),
    ).toBeInTheDocument();

    const controlsSection = screen.getByTestId("spec-controls-section");
    expect(within(controlsSection).getByText("FEAT-080-READY")).toBeInTheDocument();
    expect(
      within(controlsSection).getByText("Awaiting DB migration sign-off"),
    ).toBeInTheDocument();
    expect(
      within(controlsSection).getByText("forgecruise run unhold FEAT-080-READY"),
    ).toBeInTheDocument();
    expect(
      within(controlsSection).getByText("Verify Profile Escalated · audit-strict"),
    ).toBeInTheDocument();

    // Open SpecDrawer for post-PR held + escalated spec and verify pause_digest, CLI, Held callout, and Forced verify profile
    fireEvent.click(
      within(needsYouSection).getByRole("button", { name: "FEAT-080-POST" }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: "Spec details FEAT-080-POST",
    });
    expect(within(dialog).getByTestId("boundary-pause-digest")).toHaveTextContent(postPrDigest);
    expect(
      within(dialog).getByText(
        `forgecruise run approve-boundary FEAT-080-POST --run-id run-post --sha ${postSha} --project alpha --expected-pause-digest ${postPrDigest}`,
      ),
    ).toBeInTheDocument();
    expect(within(dialog).getByTestId("spec-hold-callout")).toHaveTextContent(
      "Release freeze window active",
    );
    expect(
      within(dialog).getByText("forgecruise run unhold FEAT-080-POST --project alpha"),
    ).toBeInTheDocument();
    expect(within(dialog).getByTestId("spec-verify-profile-badge")).toHaveTextContent(
      "Verify Profile Escalated · full-suite",
    );
    expect(within(dialog).getByText("Forced verify profile:")).toBeInTheDocument();
    expect(within(dialog).getByText("full-suite")).toBeInTheDocument();
  });

  it("excludes merged, closed, and archived specs from Active Spec Controls while preserving historical forced_verify_profile in SpecDrawer", async () => {
    const specsWithTerminalControls = [
      {
        ...MOCK_SPECS_SUMMARY[2],
        id: "FEAT-080-ACTIVE",
        title: "Active ready spec with escalated profile",
        status: "ready",
        archived: false,
        active_gate: null,
        needs_you: false,
        held: false,
        forced_verify_profile: "strict-active",
      },
      {
        ...MOCK_SPECS_SUMMARY[6],
        id: "MERGED-080-ARCHIVED",
        title: "Merged archived spec with historical escalated profile",
        status: "merged",
        archived: true,
        landed_on_default_branch: true,
        active_gate: null,
        needs_you: false,
        held: false,
        forced_verify_profile: "historical-audit",
      },
      {
        ...MOCK_SPECS_SUMMARY[6],
        id: "MERGED-080-PENDING",
        title: "Merged pending-promotion spec with escalated profile",
        status: "merged",
        archived: false,
        landed_on_default_branch: false,
        active_gate: null,
        needs_you: false,
        held: false,
        forced_verify_profile: "pending-promo-audit",
      },
      {
        ...MOCK_SPECS_SUMMARY[7],
        id: "CLOSED-080-HELD",
        title: "Closed spec with stale hold and escalated profile",
        status: "closed",
        archived: true,
        active_gate: null,
        needs_you: false,
        held: true,
        hold_reason: "Stale hold before close",
        held_by: "alice",
        forced_verify_profile: "closed-audit",
      },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), window.location.origin);
        let payload: unknown = [];
        if (url.pathname === "/api/overview") {
          payload = { ...MOCK_OVERVIEW, needs_you_count: 0 };
        } else if (url.pathname === "/api/specs") {
          payload = specsWithTerminalControls;
        } else if (url.pathname.startsWith("/api/specs/")) {
          const id = decodeURIComponent(url.pathname.slice("/api/specs/".length));
          const found = specsWithTerminalControls.find((s) => s.id === id);
          payload = found ? { ...found, body_markdown: `## Goal\nSpec ${id}` } : {};
        } else if (url.pathname === "/api/runs") {
          payload = [];
        } else if (url.pathname === "/api/harness") {
          payload = MOCK_HARNESS;
        }
        return { ok: true, status: 200, json: async () => payload } as Response;
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId("spec-controls-section")).toBeInTheDocument();
    });

    // Only the non-terminal spec appears in Active Spec Controls; merged/closed/archived stay out
    const controlsSection = screen.getByTestId("spec-controls-section");
    expect(within(controlsSection).getByText("FEAT-080-ACTIVE")).toBeInTheDocument();
    expect(
      within(controlsSection).getByText("Verify Profile Escalated · strict-active"),
    ).toBeInTheDocument();
    expect(
      within(controlsSection).queryByText("MERGED-080-ARCHIVED"),
    ).not.toBeInTheDocument();
    expect(
      within(controlsSection).queryByText("MERGED-080-PENDING"),
    ).not.toBeInTheDocument();
    expect(
      within(controlsSection).queryByText("CLOSED-080-HELD"),
    ).not.toBeInTheDocument();
    expect(
      within(controlsSection).queryByText("Stale hold before close"),
    ).not.toBeInTheDocument();

    // Opening the archived merged spec from the Archive tab still surfaces historical forced_verify_profile in SpecDrawer
    fireEvent.click(screen.getByRole("tab", { name: /Archive/i }));
    fireEvent.click(screen.getByText("MERGED-080-ARCHIVED"));

    const dialog = await screen.findByRole("dialog", {
      name: "Spec details MERGED-080-ARCHIVED",
    });
    expect(within(dialog).getByTestId("spec-verify-profile-badge")).toHaveTextContent(
      "Verify Profile Escalated · historical-audit",
    );
    expect(within(dialog).getByText("Forced verify profile:")).toBeInTheDocument();
    expect(within(dialog).getByText("historical-audit")).toBeInTheDocument();
  });

  it("wires live researching runs, Gate #5 Needs Decision cards, SpecDrawer research detail, and Harness ResearchPortfolio across the 3-view console", async () => {
    const researchSpecs = [
      {
        ...MOCK_SPECS_SUMMARY[0],
        id: "SPIKE-088-LIVE",
        title: "Active researching spike",
        kind: "spike",
        status: "active",
        active_gate: null,
        needs_you: false,
        is_live: true,
        latest_run_id: "run-res-live",
        latest_run_phase: "researching",
        research_summary: {
          attempt_id: "att-run-res-live-e1",
          run_id: "run-res-live",
          mode: "B",
          backend: "evolve-local",
          substate: "executing",
          trials_count: 6,
          kept_count: 4,
          finding: null,
          reusable_patch: false,
          active_revision: 0,
          budget_utilization_ratio: 0.5,
          has_vetoes: false,
          admissible_actions: [],
          suggested_preview_cli: null,
        },
      },
      {
        ...MOCK_SPECS_SUMMARY[0],
        id: "SPIKE-088-GATE",
        title: "Audited spike awaiting Gate #5 decision",
        kind: "spike",
        status: "needs_human",
        active_gate: "research_decision_required",
        needs_you: true,
        is_live: false,
        gate_reason: "Research audit completed (finding=supported).",
        suggested_cli:
          "forgecruise research preview SPIKE-088-GATE --action promote --to feat",
        latest_run_id: "run-res-gate",
        latest_run_phase: "needs_human",
        research_summary: {
          attempt_id: "att-run-res-gate-e1",
          run_id: "run-res-gate",
          mode: "C",
          backend: "sandbox-local",
          substate: "awaiting_decision",
          trials_count: 3,
          kept_count: 3,
          finding: "supported",
          reusable_patch: true,
          active_revision: 0,
          budget_utilization_ratio: 0.35,
          has_vetoes: false,
          admissible_actions: ["PROMOTE", "REWRITE", "DROP", "DEFER"],
          suggested_preview_cli:
            "forgecruise research preview SPIKE-088-GATE --action promote --to feat",
        },
      },
    ];
    const researchRuns = [
      {
        id: "run-res-live",
        spec_id: "SPIKE-088-LIVE",
        phase: "researching",
        branch_name: "fc/research-SPIKE-088-LIVE",
        target_branch: "main",
        autofix_round: 0,
        max_autofix_rounds: 0,
        pr_approved: false,
        coding_ms: 0,
        review_ms: 0,
        autofix_ms: 0,
        verify_ms: 0,
        stage: "full",
        status_reason: "",
        started_at: "2026-12-31T01:00:00Z",
      },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), window.location.origin);
        let payload: unknown = [];
        if (url.pathname === "/api/overview") {
          payload = { ...MOCK_OVERVIEW, needs_you_count: 1, active_runs_count: 1 };
        } else if (url.pathname === "/api/specs") {
          payload = researchSpecs;
        } else if (url.pathname === "/api/specs/SPIKE-088-GATE") {
          payload = { ...researchSpecs[1], body_markdown: "## Hypothesis\nTest." };
        } else if (url.pathname === "/api/specs/SPIKE-088-GATE/research") {
          payload = {
            spec_id: "SPIKE-088-GATE",
            title: "Audited spike awaiting Gate #5 decision",
            run_id: "run-res-gate",
            attempt_id: "att-run-res-gate-e1",
            epoch: 1,
            backend: "sandbox-local",
            substate: "awaiting_decision",
            active_revision: 0,
            base_oid: "a".repeat(40),
            policy_sha: "b".repeat(64),
            created_at: "2026-12-31T01:00:00Z",
            updated_at: "2026-12-31T01:05:00Z",
            contract_summary: {
              question: "Does batching cut p95?",
              backend: "sandbox-local",
              mode: "C",
              stage_two: "none",
              baseline_h0: "Unbatched writes",
              intervention_h1: "Batched writes",
              falsifier: "Throughput drops",
            },
            trials: [],
            decision_history: [],
            report_excerpt: "Confirmed by replay.",
            suggested_preview_cli:
              "forgecruise research preview SPIKE-088-GATE --action promote --to feat",
          };
        } else if (url.pathname === "/api/runs") {
          payload = researchRuns;
        } else if (url.pathname === "/api/runs/run-res-live") {
          payload = { ...researchRuns[0], steps: [], findings: [] };
        } else if (url.pathname === "/api/specs/SPIKE-088-LIVE/research") {
          payload = {
            spec_id: "SPIKE-088-LIVE",
            title: "Active researching spike",
            run_id: "run-res-live",
            attempt_id: "att-run-res-live-e1",
            epoch: 1,
            backend: "evolve-local",
            substate: "executing",
            active_revision: 0,
            base_oid: "a".repeat(40),
            policy_sha: "b".repeat(64),
            created_at: "2026-12-31T01:00:00Z",
            updated_at: "2026-12-31T01:05:00Z",
            trials: [],
            decision_history: [],
            report_excerpt: "",
          };
        } else if (url.pathname === "/api/harness") {
          payload = {
            ...MOCK_HARNESS,
            research_portfolio: {
              total_attempts: 2,
              audited_decisions_count: 1,
              claimed_wins_count: 1,
              independently_confirmed_count: 1,
              invalid_veto_count: 0,
              falsified_count: 0,
              inconclusive_count: 0,
              budget_discrepancy_count: 0,
              active_research_lessons_count: 1,
              research_lesson_reversal_count: 0,
            },
          };
        }
        return { ok: true, status: 200, json: async () => payload } as Response;
      }),
    );

    render(<App />);

    // 1. SpecsView: Live strip tracks researching run & Needs You card renders Needs Decision
    await waitFor(() => {
      expect(screen.getAllByText("Needs Decision").length).toBeGreaterThanOrEqual(1);
    });
    const liveRegion = screen.getByLabelText("Live active runs");
    expect(within(liveRegion).getByText(/SPIKE-088-LIVE/)).toBeInTheDocument();

    // Opening SpecDrawer loads /api/specs/SPIKE-088-GATE/research
    fireEvent.click(
      within(screen.getByRole("region", { name: "Needs You gates" })).getByText(
        "SPIKE-088-GATE",
      ),
    );
    await waitFor(() => {
      expect(screen.getByText("Unbatched writes")).toBeInTheDocument();
      expect(screen.getByText("Batched writes")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: "Close spec drawer" }));

    // 2. RunsView: Live filter includes researching run
    fireEvent.click(screen.getByRole("button", { name: /Runs/i }));
    const phaseGroup = await screen.findByRole("group", {
      name: "Filter runs by phase",
    });
    fireEvent.click(within(phaseGroup).getByRole("button", { name: "Live" }));
    expect(screen.getAllByText("run-res-live").length).toBeGreaterThanOrEqual(1);

    // 3. HarnessView: ResearchPortfolioPanel renders alongside delivery telemetry
    fireEvent.click(screen.getByRole("button", { name: /Harness/i }));
    await waitFor(() => {
      expect(screen.getByTestId("research-portfolio-panel")).toBeInTheDocument();
    });
  });
});
