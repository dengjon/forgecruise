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
    window.history.replaceState(null, "", "/");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        let payload: unknown = {};
        if (url.startsWith("/api/projects")) payload = [];
        else if (url.startsWith("/api/overview")) payload = MOCK_OVERVIEW;
        else if (url.startsWith("/api/specs")) payload = MOCK_SPECS;
        else if (url.includes("/api/runs/run-001")) payload = MOCK_RUN_DETAIL;
        else if (url.startsWith("/api/runs")) payload = MOCK_RUNS;
        else if (url.startsWith("/api/harness")) payload = MOCK_HARNESS;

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
        if (url.startsWith("/api/projects")) payload = [];
        else if (url.startsWith("/api/overview")) payload = MOCK_OVERVIEW;
        else if (url.startsWith("/api/specs")) payload = promoSpecs;
        else if (url.includes("/api/runs/run-001")) payload = MOCK_RUN_DETAIL;
        else if (url.startsWith("/api/runs")) payload = MOCK_RUNS;
        else if (url.startsWith("/api/harness")) payload = MOCK_HARNESS;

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
        depends_on: [],
        spec_review: false,
        spec_approved: false,
        allowed_paths: ["src/"],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "## Goal\nFix timeout.\n",
        file_path: "specs/active/FIX-101-remote-laptop-failure/spec.md",
        archived: false,
        dependents: [],
        unmet_dependencies: [],
        active_gate: "circuit_breaker_tripped",
        gate_reason: "Local Dispatch verification failed after 2 autofix rounds",
        suggested_cli: "forgecruise run retry FIX-101 --project alpha",
        latest_run_id: "run-101",
        latest_run_phase: "needs_human",
        autofix_round: 2,
        pr_number: null,
        pr_url: null,
        handoff_stage: "dispatch",
        handoff_state: "needs_human",
        executor_host: "macbook-alice",
        dispatch_error_excerpt: "AssertionError: token refresh returned 500",
        handoff: {
          schema_version: "v1",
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
        depends_on: [],
        spec_review: true,
        spec_approved: true,
        allowed_paths: ["pkg/"],
        authorized_protected_paths: [],
        verify_cmd: null,
        body_markdown: "## Goal\nConverge on shared host.\n",
        file_path: "specs/active/FEAT-202-gitlab-converge-job/spec.md",
        archived: false,
        dependents: [],
        unmet_dependencies: [],
        active_gate: null,
        gate_reason: "",
        suggested_cli: null,
        latest_run_id: "run-202",
        latest_run_phase: "in_review",
        autofix_round: 0,
        pr_number: 42,
        pr_url: "https://gitlab.com/org/beta/-/merge_requests/42",
        handoff_stage: "converge",
        handoff_state: "converging",
        executor_host: "ci-runner-01",
        dispatch_error_excerpt: null,
        handoff: null,
      },
    ];

    const multiRuns = [
      {
        ...MOCK_RUNS[0],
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
      const specOwners = new Map(multiSpecs.map((s) => [`${s.project_id}:${s.id}`, s.owner]));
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
          needs_you_count: filteredSpecs.filter((s) => s.active_gate != null).length,
          active_runs_count: filteredRuns.filter((r) => r.phase === "in_review").length,
        };
      } else if (parsed.pathname === "/api/specs") {
        payload = filteredSpecs;
      } else if (parsed.pathname === "/api/runs") {
        payload = filteredRuns;
      } else if (parsed.pathname === "/api/runs/run-101") {
        payload = { ...multiRuns[0], steps: [], findings: [] };
      } else if (parsed.pathname === "/api/runs/run-202") {
        payload = { ...multiRuns[1], steps: [], findings: [] };
      } else if (parsed.pathname === "/api/harness") {
        payload = {
          ...MOCK_HARNESS,
          telemetry: { ...MOCK_HARNESS.telemetry, total_runs: filteredRuns.length },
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

    // 1. All Projects view shows both projects, remote Dispatch failure banner, and ADE badges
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

    // Shared Converge badge shown on beta's active card, without ADE badges (null)
    const activeLane = screen.getByLabelText("Lane Active");
    expect(within(activeLane).getByText("FEAT-202")).toBeInTheDocument();
    expect(within(activeLane).getByText("Shared Converge · ci-runner-01")).toBeInTheDocument();
    expect(within(activeLane).queryByText(/ADE:/)).not.toBeInTheDocument();

    // Open FIX-101 drawer and verify remote Dispatch failure excerpt & ADE context
    fireEvent.click(within(needsYouSection).getByText("FIX-101"));
    const drawer = await screen.findByRole("dialog", { name: "Spec details FIX-101" });
    expect(
      within(drawer).getByText("AssertionError: token refresh returned 500"),
    ).toBeInTheDocument();
    expect(within(drawer).getByText("ADE: orca")).toBeInTheDocument();
    fireEvent.click(within(drawer).getByRole("button", { name: "Close spec drawer" }));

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

    // 3. Switch back to All Projects, then select Owner = Mine (@alice from localStorage)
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
    expect(screen.getAllByText("FIX-101").length).toBeGreaterThanOrEqual(1);

    // Switch to Runs view under Mine (@alice) -> verifies stage, executor_host, and ADE metadata
    fireEvent.click(screen.getByRole("button", { name: /Runs/i }));
    await waitFor(() => {
      expect(screen.getAllByText("Local Dispatch · macbook-alice").length).toBeGreaterThanOrEqual(
        1,
      );
      expect(screen.getByText("ADE: orca")).toBeInTheDocument();
      expect(screen.getByText("session: sess-alpha-01")).toBeInTheDocument();
    });

    // Switch Owner filter to specific discovered owner @bob -> shows beta run only
    fireEvent.change(ownerSelect, { target: { value: "bob" } });
    await waitFor(() => {
      expect(window.location.search).toContain("owner=bob");
    });
    await waitFor(() => {
      expect(
        screen.getAllByText("Shared Converge · ci-runner-01").length,
      ).toBeGreaterThanOrEqual(1);
      expect(screen.queryByText("ADE: orca")).not.toBeInTheDocument();
      expect(screen.queryByText("Local Dispatch · macbook-alice")).not.toBeInTheDocument();
    });
  });
});
