import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { PolicyLabRefTab, PolicySimulatorId } from "../utils/urlState";
import { PolicyLabView } from "../views/PolicyLabView";
import { loadRealExplorerData } from "./realDataHelper";

function RealPolicyLabHarness({
  initialLab = "configs",
  initialPolicy = "gates",
  onJumpToModule = vi.fn(),
}: {
  initialLab?: PolicyLabRefTab;
  initialPolicy?: PolicySimulatorId;
  onJumpToModule?: (modulePath: string, symbolName?: string) => void;
}) {
  const data = loadRealExplorerData();
  const [lab, setLab] = useState<PolicyLabRefTab>(initialLab);
  const [policy, setPolicy] = useState<PolicySimulatorId>(initialPolicy);

  return (
    <PolicyLabView
      configs={data.configs}
      models={data.models}
      cliCommands={data.cli_commands}
      apiRoutes={data.api_routes}
      activeLabTab={lab}
      activePolicy={policy}
      theme="light"
      explorerMeta={{ repoRoot: "", mode: "static" }}
      onLabTabChange={setLab}
      onPolicyChange={setPolicy}
      onJumpToModule={onJumpToModule}
    />
  );
}

describe("PolicyLabView (real extracted contracts & 4 deterministic simulators)", () => {
  afterEach(() => {
    cleanup();
  });

  it("renders reflected configs, models/enums, CLI commands, and 100% read-only GET API routes with CodeSpotlight", () => {
    render(<RealPolicyLabHarness />);

    // 1. Configs tab shows 5-layer precedence chain and real fields
    expect(screen.getByTestId("ref-panel-configs")).toHaveTextContent(
      "workspace.yaml",
    );
    expect(screen.getByTestId("ref-panel-configs")).toHaveTextContent(
      "poc_gate_mode",
    );

    // Clicking a config row opens Shiki CodeSpotlight
    fireEvent.click(
      screen.getByTestId("config-row-ReviewPolicyConfig.poc_gate_mode"),
    );
    expect(screen.getByTestId("policy-spotlight-drawer")).toHaveTextContent(
      "ReviewPolicyConfig.poc_gate_mode",
    );

    // 2. Models & Enums tab
    fireEvent.click(screen.getByTestId("ref-tab-models"));
    expect(screen.getByTestId("ref-panel-models")).toHaveTextContent(
      "NeedsHumanGate",
    );
    fireEvent.click(screen.getByTestId("model-row-NeedsHumanGate"));
    expect(screen.getByTestId("policy-spotlight-drawer")).toHaveTextContent(
      "forgecruise/models.py",
    );

    // 3. CLI tab
    fireEvent.click(screen.getByTestId("ref-tab-cli"));
    expect(screen.getByTestId("ref-panel-cli")).toHaveTextContent(
      "forgecruise run once",
    );

    // 4. Read-Only API routes tab proves 0 write endpoints
    fireEvent.click(screen.getByTestId("ref-tab-api"));
    expect(screen.getByTestId("api-readonly-proof")).toHaveTextContent(
      "0 WRITE ENDPOINTS",
    );
    expect(screen.getByTestId("ref-panel-api")).toHaveTextContent(
      "/api/events",
    );
  });

  it("Simulator 1 (Four-Gate & Path Boundary) deterministically enforces all 4 gates including dotdir protection", () => {
    render(<RealPolicyLabHarness initialPolicy="gates" />);

    // Default: kind=feat, spec_approved=false -> Gate 1 spec_review_required
    expect(screen.getByTestId("sim-gates-verdict")).toHaveTextContent(
      "spec_review_required",
    );
    expect(screen.getByTestId("sim-gates-cli")).toHaveTextContent(
      "forgecruise spec approve FEAT-024",
    );

    // Approve spec -> Gate 1 passes; target_branch=main & pr_approved=false -> Gate 4 awaiting_pr_approval
    fireEvent.click(screen.getByTestId("sim-gates-spec-approved"));
    expect(screen.getByTestId("sim-gates-verdict")).toHaveTextContent(
      "awaiting_pr_approval",
    );
    expect(screen.getByTestId("sim-gates-cli")).toHaveTextContent(
      "forgecruise pr approve FEAT-024",
    );

    // Touch dotdir .github/workflows/ci.yml -> Gate 2 path_boundary_violation
    fireEvent.click(
      screen.getByTestId("sim-gates-preset-.github/workflows/ci.yml"),
    );
    expect(screen.getByTestId("sim-gates-verdict")).toHaveTextContent(
      "path_boundary_violation",
    );
    expect(
      screen.getByTestId("sim-gate-stage-path_boundary_violation"),
    ).toHaveTextContent(".github/workflows/ci.yml");

    // Authorize .github/ -> passes Gate 2 again; switch branch to feat/stream -> all 4 gates pass
    fireEvent.change(screen.getByTestId("sim-gates-authorized"), {
      target: { value: ".github/" },
    });
    fireEvent.change(screen.getByTestId("sim-gates-branch"), {
      target: { value: "feat/stream" },
    });
    expect(screen.getByTestId("sim-gates-verdict")).toHaveTextContent(
      "全部四道门控放行",
    );

    // Open source & unit test anchors cleanly
    fireEvent.click(screen.getByTestId("sim-anchor-impl"));
    expect(screen.getByTestId("policy-spotlight-drawer")).toHaveTextContent(
      "evaluate_path_boundaries",
    );
    fireEvent.click(screen.getByTestId("sim-anchor-test"));
    expect(screen.getByTestId("policy-spotlight-drawer")).toHaveTextContent(
      "test_evaluate_path_boundaries_preserves_leading_dot_paths",
    );
  });

  it("Simulator 2 (PoC Gate Matrix) deterministically evaluates exit codes 0, 1, 124 and inconclusive policies", () => {
    render(<RealPolicyLabHarness initialPolicy="poc" />);

    // Default: blocking_only, exit 1 -> confirmed_by_poc, BLOCKS MERGE
    expect(screen.getByTestId("sim-poc-status-badge")).toHaveTextContent(
      "poc_status: confirmed",
    );
    expect(screen.getByTestId("sim-poc-disposition-badge")).toHaveTextContent(
      "disposition: confirmed_by_poc",
    );
    expect(screen.getByTestId("sim-poc-blocking-badge")).toHaveTextContent(
      "BLOCKS MERGE",
    );

    // Exit 0 -> refuted_by_poc, NON-BLOCKING
    fireEvent.click(screen.getByTestId("sim-poc-exit-0"));
    expect(screen.getByTestId("sim-poc-status-badge")).toHaveTextContent(
      "poc_status: refuted",
    );
    expect(screen.getByTestId("sim-poc-disposition-badge")).toHaveTextContent(
      "disposition: refuted_by_poc",
    );
    expect(screen.getByTestId("sim-poc-blocking-badge")).toHaveTextContent(
      "NON-BLOCKING",
    );

    // Exit 124 timeout + keep_blocking -> inconclusive, BLOCKS MERGE
    fireEvent.click(screen.getByTestId("sim-poc-exit-124"));
    expect(screen.getByTestId("sim-poc-status-badge")).toHaveTextContent(
      "poc_status: inconclusive",
    );
    expect(screen.getByTestId("sim-poc-blocking-badge")).toHaveTextContent(
      "BLOCKS MERGE",
    );

    // Switch inconclusive policy to downgrade -> NON-BLOCKING
    fireEvent.change(screen.getByTestId("sim-poc-inconclusive"), {
      target: { value: "downgrade" },
    });
    expect(screen.getByTestId("sim-poc-blocking-badge")).toHaveTextContent(
      "NON-BLOCKING",
    );
  });

  it("Simulator 3 (Epistemic Isolation) updates run_coding lessons while keeping run_review strictly at 0", () => {
    render(<RealPolicyLabHarness initialPolicy="epistemic" />);

    // Default: LES-001 active, LES-002 candidate, LES-003 archived -> coding gets 1, review gets 0
    expect(screen.getByTestId("sim-epistemic-coding-count")).toHaveTextContent(
      "注入 1 条经验",
    );
    expect(screen.getByTestId("sim-epistemic-review-count")).toHaveTextContent(
      "lessons_injected: [] (0)",
    );

    // Activate LES-002 -> coding gets 2, review STILL 0
    fireEvent.click(screen.getByTestId("sim-lesson-LES-002-active"));
    expect(screen.getByTestId("sim-epistemic-coding-count")).toHaveTextContent(
      "注入 2 条经验",
    );
    expect(screen.getByTestId("sim-epistemic-coding-prompt")).toHaveTextContent(
      "LES-002",
    );
    expect(screen.getByTestId("sim-epistemic-review-count")).toHaveTextContent(
      "lessons_injected: [] (0)",
    );

    // Archive LES-001 -> coding drops to 1, review STILL 0
    fireEvent.click(screen.getByTestId("sim-lesson-LES-001-archived"));
    expect(screen.getByTestId("sim-epistemic-coding-count")).toHaveTextContent(
      "注入 1 条经验",
    );
    expect(screen.getByTestId("sim-epistemic-review-count")).toHaveTextContent(
      "lessons_injected: [] (0)",
    );
  });

  it("Simulator 4 (Concurrency & Merge Freshness) switches deterministically across defer/allow, branches, and freshness policies", () => {
    render(<RealPolicyLabHarness initialPolicy="concurrency" />);

    // Default: same branch + overlapping paths + defer -> DEFERRED + trial_merge_verify
    expect(screen.getByTestId("sim-conc-dispatch-badge")).toHaveTextContent(
      "DEFERRED",
    );
    expect(screen.getByTestId("sim-conc-merge-badge")).toHaveTextContent(
      "merge: trial_merge_verify",
    );

    // Switch overlap policy to allow -> PARALLEL
    fireEvent.change(screen.getByTestId("sim-conc-overlap-policy"), {
      target: { value: "allow" },
    });
    expect(screen.getByTestId("sim-conc-dispatch-badge")).toHaveTextContent(
      "PARALLEL",
    );

    // Back to defer, but change Spec B branch -> PARALLEL & direct_merge
    fireEvent.change(screen.getByTestId("sim-conc-overlap-policy"), {
      target: { value: "defer" },
    });
    fireEvent.change(screen.getByTestId("sim-conc-branch-b"), {
      target: { value: "feat/other" },
    });
    expect(screen.getByTestId("sim-conc-dispatch-badge")).toHaveTextContent(
      "PARALLEL",
    );
    expect(screen.getByTestId("sim-conc-merge-badge")).toHaveTextContent(
      "merge: direct_merge",
    );

    // Back to same branch + merge_if_clean -> fast path
    fireEvent.change(screen.getByTestId("sim-conc-branch-b"), {
      target: { value: "feat/concurrent" },
    });
    fireEvent.change(screen.getByTestId("sim-conc-freshness-policy"), {
      target: { value: "merge_if_clean" },
    });
    expect(screen.getByTestId("sim-conc-merge-badge")).toHaveTextContent(
      "merge: merge_if_clean_fast_path",
    );
  });
});
