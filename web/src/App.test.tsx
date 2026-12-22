import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";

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
    ready: 1,
    active: 0,
    needs_human: 1,
    merged: 1,
    closed: 0,
  },
  needs_you_count: 2,
  active_runs_count: 0,
  active_lessons_count: 1,
  latest_event_id: 6,
};

const MOCK_SPECS = [
  {
    id: "REFACTOR-001",
    slug: "streamline-wal",
    title: "Streamline SQLite WAL timeline queries",
    kind: "refactor",
    status: "needs_human",
    target_branch: "main",
    depends_on: [],
    spec_review: false,
    spec_approved: false,
    allowed_paths: ["app/"],
    authorized_protected_paths: [],
    verify_cmd: null,
    body_markdown: "## Goal\nOptimize timeline queries.\n",
    file_path: "specs/active/REFACTOR-001-streamline-wal/spec.md",
    archived: false,
    dependents: ["FEAT-001"],
    unmet_dependencies: [],
    active_gate: "awaiting_pr_approval",
    gate_reason: "Protected branch 'main' requires human PR approval.",
    suggested_cli: "forgecruise pr approve REFACTOR-001",
    latest_run_id: "run-001",
    latest_run_phase: "needs_human",
    autofix_round: 1,
    pr_number: 2,
    pr_url: "local://pr/2",
  },
  {
    id: "FEAT-001",
    slug: "latency-cards",
    title: "Surface P50 and P95 stage latency cards",
    kind: "feat",
    status: "review_required",
    target_branch: "main",
    depends_on: ["REFACTOR-001"],
    spec_review: true,
    spec_approved: false,
    allowed_paths: ["app/"],
    authorized_protected_paths: [],
    verify_cmd: null,
    body_markdown: "## Goal\nDisplay stage percentiles.\n",
    file_path: "specs/active/FEAT-001-latency-cards/spec.md",
    archived: false,
    dependents: [],
    unmet_dependencies: ["REFACTOR-001"],
    active_gate: "spec_review_required",
    gate_reason: "Spec contract requires human approval before autonomous dispatch.",
    suggested_cli: "forgecruise spec approve FEAT-001",
    latest_run_id: null,
    latest_run_phase: null,
    autofix_round: 0,
    pr_number: null,
    pr_url: null,
  },
];

const MOCK_RUNS = [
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
    pr_url: "local://pr/2",
    pr_approved: false,
    merge_sha: null,
    needs_human_gate: "awaiting_pr_approval",
    status_reason: "Protected branch 'main' requires human PR approval.",
    suggested_cli: "forgecruise pr approve REFACTOR-001",
    lessons_used: ["LES-001"],
    changed_files: ["app/core.py"],
    coding_ms: 120,
    review_ms: 85,
    autofix_ms: 65,
    verify_ms: 210,
    started_at: "2026-12-21T08:00:00Z",
    updated_at: "2026-12-21T08:01:00Z",
    finished_at: null,
  },
];

const MOCK_RUN_DETAIL = {
  ...MOCK_RUNS[0],
  steps: [
    {
      id: "step-1",
      run_id: "run-001",
      round_num: 0,
      kind: "coding",
      status: "passed",
      summary: "Applied initial worktree changes",
      duration_ms: 120,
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
      duration_ms: 85,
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
      sample_reason: "Touched protected_paths without authorization: tests/test_core.py",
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

describe("ForgeCruise 3-View Engineering Console", () => {
  beforeEach(() => {
    window.localStorage.clear();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        let payload: unknown = {};
        if (url.endsWith("/api/overview")) payload = MOCK_OVERVIEW;
        else if (url.endsWith("/api/specs")) payload = MOCK_SPECS;
        else if (url.endsWith("/api/runs")) payload = MOCK_RUNS;
        else if (url.includes("/api/runs/run-001")) payload = MOCK_RUN_DETAIL;
        else if (url.endsWith("/api/harness")) payload = MOCK_HARNESS;

        return {
          ok: true,
          status: 200,
          json: async () => payload,
        } as Response;
      }),
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders Board Needs You callouts, navigates depends_on pills, switches Runs & Harness views, and toggles Light/Dark theme", async () => {
    render(<App />);

    // 1. Board view & Needs You CLI copy callouts
    await waitFor(() => {
      expect(screen.getByText("Needs You (2)")).toBeInTheDocument();
    });
    expect(
      screen.getByText("forgecruise pr approve REFACTOR-001"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("forgecruise spec approve FEAT-001"),
    ).toBeInTheDocument();

    // 2. Click inline upstream dependency pill on FEAT-001 card -> opens SpecDrawer for REFACTOR-001
    const upstreamBtn = screen.getByRole("button", {
      name: "Open upstream dependency REFACTOR-001",
    });
    fireEvent.click(upstreamBtn);

    const dialog = await screen.findByRole("dialog", {
      name: "Spec details REFACTOR-001",
    });
    expect(dialog).toBeInTheDocument();

    // Navigate downstream from inside SpecDrawer to FEAT-001
    const downstreamDrawerBtn = within(dialog).getByRole("button", {
      name: "FEAT-001",
    });
    fireEvent.click(downstreamDrawerBtn);
    await waitFor(() => {
      expect(
        screen.getByRole("dialog", { name: "Spec details FEAT-001" }),
      ).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Close spec drawer" }));

    // 3. Switch to Runs view -> verify timeline, Reviewer isolation badge, and findings
    fireEvent.click(screen.getByRole("button", { name: /Runs/i }));
    await waitFor(() => {
      expect(
        screen.getByText("Multi-Round Execution Timeline"),
      ).toBeInTheDocument();
    });
    expect(
      screen.getByText("0 Lessons · Isolated Reviewer"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Consider extracting SQL constant"),
    ).toBeInTheDocument();

    // 4. Switch to Harness view -> verify KPIs, Suggestions CLI command, and Lessons catalog
    fireEvent.click(screen.getByRole("button", { name: /Harness/i }));
    await waitFor(() => {
      expect(
        screen.getByText("Advisory Improvement Suggestions"),
      ).toBeInTheDocument();
    });
    expect(
      screen.getAllByText("forgecruise lesson activate LES-002").length,
    ).toBeGreaterThanOrEqual(2);
    expect(
      screen.getByText("Keep FastAPI routes strictly read-only"),
    ).toBeInTheDocument();

    // 5. Light / Dark theme toggle
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    fireEvent.click(screen.getByRole("button", { name: "Toggle theme" }));
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
    fireEvent.click(screen.getByRole("button", { name: "Toggle theme" }));
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
  });

  it("supports branch filtering, Promotion progress, Pending promotion badge, and member <-> Promotion navigation", async () => {
    const promoSpecs = [
      ...MOCK_SPECS,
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
        spec_review: false,
        spec_approved: false,
        allowed_paths: ["app/"],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "## Goal\nPart one on integration branch.\n",
        file_path: "specs/archive/FIX-010-collab-part-one/spec.md",
        archived: true,
        dependents: ["PROMOTE-001"],
        unmet_dependencies: [],
        active_gate: null,
        gate_reason: "",
        suggested_cli: null,
        latest_run_id: null,
        latest_run_phase: null,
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
        spec_review: false,
        spec_approved: true,
        allowed_paths: ["app/"],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "## Goal\nPart two on integration branch.\n",
        file_path: "specs/active/FEAT-011-collab-part-two/spec.md",
        archived: false,
        dependents: ["PROMOTE-001"],
        unmet_dependencies: [],
        active_gate: null,
        gate_reason: "",
        suggested_cli: "forgecruise run once --spec FEAT-011",
        latest_run_id: null,
        latest_run_phase: null,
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
        spec_review: false,
        spec_approved: false,
        allowed_paths: [],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "## Goal\nPromote integration branch into main.\n",
        file_path: "specs/active/PROMOTE-001-promote-multi-mode-collab/spec.md",
        archived: false,
        dependents: [],
        unmet_dependencies: ["FEAT-011"],
        active_gate: null,
        gate_reason: "",
        suggested_cli: null,
        latest_run_id: null,
        latest_run_phase: null,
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
        const url = String(input);
        let payload: unknown = {};
        if (url.endsWith("/api/overview")) payload = MOCK_OVERVIEW;
        else if (url.endsWith("/api/specs")) payload = promoSpecs;
        else if (url.endsWith("/api/runs")) payload = MOCK_RUNS;
        else if (url.includes("/api/runs/run-001")) payload = MOCK_RUN_DETAIL;
        else if (url.endsWith("/api/harness")) payload = MOCK_HARNESS;

        return {
          ok: true,
          status: 200,
          json: async () => payload,
        } as Response;
      }),
    );

    render(<App />);

    // Promotion card shows Promote badge and progress pill; merged child shows Pending promotion
    await waitFor(() => {
      expect(
        screen.getByText("Promote: feat/multi-mode-collab -> main"),
      ).toBeInTheDocument();
    });
    expect(screen.getByText("1/2 merged")).toBeInTheDocument();
    expect(screen.getByText("Pending promotion")).toBeInTheDocument();

    // Branch filter narrows Board lanes to feat/multi-mode-collab members + PROMOTE-001
    const branchSelect = screen.getByLabelText("Filter by branch");
    fireEvent.change(branchSelect, {
      target: { value: "feat/multi-mode-collab" },
    });

    const draftLane = screen.getByLabelText("Lane Draft & Gate");
    expect(within(draftLane).queryByText("FEAT-001")).not.toBeInTheDocument();
    expect(
      screen.getByText("Promote feat/multi-mode-collab into main"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Land integration branch part one"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Land integration branch part two"),
    ).toBeInTheDocument();

    // Open PROMOTE-001 drawer -> shows Promotion details, merge_strategy, and member pills
    fireEvent.click(screen.getByText("Promote feat/multi-mode-collab into main"));
    const promoDialog = await screen.findByRole("dialog", {
      name: "Spec details PROMOTE-001",
    });
    expect(
      within(promoDialog).getByText("Promote: feat/multi-mode-collab -> main"),
    ).toBeInTheDocument();
    expect(within(promoDialog).getByText("strategy: merge")).toBeInTheDocument();
    expect(within(promoDialog).getByText("1/2 merged")).toBeInTheDocument();

    // Navigate from Promotion drawer to member FIX-010
    fireEvent.click(
      within(promoDialog).getByRole("button", { name: "Open branch member FIX-010" }),
    );
    const memberDialog = await screen.findByRole("dialog", {
      name: "Spec details FIX-010",
    });
    expect(within(memberDialog).getByText("Base Branch")).toBeInTheDocument();
    expect(within(memberDialog).getAllByText("Pending promotion").length).toBeGreaterThanOrEqual(
      1,
    );

    // Reverse quick-jump from member FIX-010 back to PROMOTE-001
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
});
