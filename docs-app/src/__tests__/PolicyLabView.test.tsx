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

  it("defaults configs to 16 curated core knobs, expands to all 219 items on toggle or search, and renders models/CLI/read-only API", () => {
    render(<RealPolicyLabHarness />);

    // 1. Configs tab defaults to curated 16 core policy knobs
    const configsPanel = screen.getByTestId("ref-panel-configs");
    expect(configsPanel).toHaveTextContent("workspace.yaml");
    expect(configsPanel).toHaveTextContent("poc_gate_mode");
    expect(screen.getByTestId("config-mode-core")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByTestId("config-visible-count")).toHaveTextContent(
      "当前显示 16 / 219 项",
    );

    // Clicking a core config row opens Shiki CodeSpotlight
    fireEvent.click(
      screen.getByTestId("config-row-ReviewPolicyConfig.poc_gate_mode"),
    );
    expect(screen.getByTestId("policy-spotlight-drawer")).toHaveTextContent(
      "ReviewPolicyConfig.poc_gate_mode",
    );

    // 1-click expand to all 219 reflected fields
    fireEvent.click(screen.getByTestId("config-mode-all"));
    expect(screen.getByTestId("config-visible-count")).toHaveTextContent(
      "当前显示 219 / 219 项",
    );

    // Collapse back to curated core, then verify typing in search auto-expands across all 219 fields
    fireEvent.click(screen.getByTestId("config-mode-core"));
    expect(screen.getByTestId("config-visible-count")).toHaveTextContent(
      "当前显示 16 / 219 项",
    );
    fireEvent.change(screen.getByTestId("policy-ref-search"), {
      target: { value: "default_verify_cmd" },
    });
    expect(screen.getByTestId("config-auto-expanded-badge")).toHaveTextContent(
      "搜索已自动展开全部 219 项",
    );
    expect(configsPanel).toHaveTextContent("default_verify_cmd");

    // Clear search for remaining tab checks
    fireEvent.change(screen.getByTestId("policy-ref-search"), {
      target: { value: "" },
    });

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

  it("Simulator 1 (GatePipelineDiagram + Scenario Presets) visualizes pass/blocked/skipped pipeline transitions", () => {
    render(<RealPolicyLabHarness initialPolicy="gates" />);

    expect(screen.getByTestId("gate-pipeline-diagram")).toBeInTheDocument();

    // Default: kind=feat, spec_approved=false -> Gate 1 spec_review_required
    expect(screen.getByTestId("sim-gates-verdict")).toHaveTextContent(
      "spec_review_required",
    );
    expect(screen.getByTestId("sim-gates-cli")).toHaveTextContent(
      "forgecruise spec approve FEAT-024",
    );
    expect(
      screen.getByTestId("sim-gate-stage-spec_review_required"),
    ).toHaveAttribute("data-status", "blocked");
    expect(
      screen.getByTestId("sim-gate-stage-path_boundary_violation"),
    ).toHaveAttribute("data-status", "skipped");
    expect(screen.getByTestId("sim-gate-stage-squash_merge")).toHaveAttribute(
      "data-status",
      "skipped",
    );

    // Preset ①: 特性分支全自动闭环 -> all 4 gates + Stage 5 Squash Merge pass
    fireEvent.click(screen.getByTestId("scenario-preset-gate-auto-close"));
    expect(screen.getByTestId("sim-gates-verdict")).toHaveTextContent(
      "全部四道门控放行",
    );
    expect(
      screen.getByTestId("sim-gate-stage-spec_review_required"),
    ).toHaveAttribute("data-status", "passed");
    expect(
      screen.getByTestId("sim-gate-stage-path_boundary_violation"),
    ).toHaveAttribute("data-status", "passed");
    expect(
      screen.getByTestId("sim-gate-stage-awaiting_pr_approval"),
    ).toHaveAttribute("data-status", "passed");
    expect(screen.getByTestId("sim-gate-stage-squash_merge")).toHaveAttribute(
      "data-status",
      "passed",
    );

    // Preset ②: 越权修改 tests/ 被硬拦截 -> Gate 2 blocked, downstream skipped
    fireEvent.click(screen.getByTestId("scenario-preset-gate-tests-blocked"));
    expect(screen.getByTestId("sim-gates-verdict")).toHaveTextContent(
      "path_boundary_violation",
    );
    expect(
      screen.getByTestId("sim-gate-stage-path_boundary_violation"),
    ).toHaveAttribute("data-status", "blocked");
    expect(
      screen.getByTestId("sim-gate-stage-circuit_breaker_tripped"),
    ).toHaveAttribute("data-status", "skipped");

    // Preset ③: 未授权触碰 .github/ CI 配置 -> dotdir protected path blocked
    fireEvent.click(screen.getByTestId("scenario-preset-gate-github-blocked"));
    expect(
      screen.getByTestId("sim-gate-stage-path_boundary_violation"),
    ).toHaveTextContent(".github/workflows/ci.yml");

    // Preset ⑤: 受保护主干 main 等待 PR 审批 -> Gate 4 blocked
    fireEvent.click(screen.getByTestId("scenario-preset-gate-main-pr"));
    expect(screen.getByTestId("sim-gates-verdict")).toHaveTextContent(
      "awaiting_pr_approval",
    );
    expect(screen.getByTestId("sim-gates-cli")).toHaveTextContent(
      "forgecruise pr approve FEAT-024",
    );

    // Authorize .github/ manually after touching it, switch branch -> all 4 gates pass
    fireEvent.click(
      screen.getByTestId("sim-gates-preset-.github/workflows/ci.yml"),
    );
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

  it("Simulator 2 (PoC Gate Matrix + Presets) deterministically evaluates exit codes 0, 1, 2, 124 and inconclusive policies", () => {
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

    // Preset ①: Exit 0 -> refuted_by_poc, NON-BLOCKING
    fireEvent.click(screen.getByTestId("scenario-preset-poc-exit-0"));
    expect(screen.getByTestId("sim-poc-status-badge")).toHaveTextContent(
      "poc_status: refuted",
    );
    expect(screen.getByTestId("sim-poc-disposition-badge")).toHaveTextContent(
      "disposition: refuted_by_poc",
    );
    expect(screen.getByTestId("sim-poc-blocking-badge")).toHaveTextContent(
      "NON-BLOCKING",
    );

    // Preset ③: Exit 124 timeout + keep_blocking -> inconclusive, BLOCKS MERGE
    fireEvent.click(screen.getByTestId("scenario-preset-poc-exit-124"));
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

    // Preset ④: Exit 2 collection error -> inconclusive + keep_blocking
    fireEvent.click(screen.getByTestId("scenario-preset-poc-exit-2"));
    expect(screen.getByTestId("sim-poc-status-badge")).toHaveTextContent(
      "poc_status: inconclusive",
    );
    expect(screen.getByTestId("sim-poc-blocking-badge")).toHaveTextContent(
      "BLOCKS MERGE",
    );
  });

  it("Simulator 3 (EpistemicRoutingDiagram + Presets) updates live active counts while keeping run_review strictly at 0", () => {
    render(<RealPolicyLabHarness initialPolicy="epistemic" />);

    expect(screen.getByTestId("epistemic-routing-diagram")).toBeInTheDocument();
    expect(
      screen.getByTestId("epistemic-firewall-barrier"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("epistemic-routing-active-count"),
    ).toHaveTextContent("active: 1 / 3");
    expect(screen.getByTestId("epistemic-route-review")).toHaveTextContent(
      "lessons_injected: [] (恒为 0)",
    );

    // Default: LES-001 active, LES-002 candidate, LES-003 archived -> coding gets 1, review gets 0
    expect(screen.getByTestId("sim-epistemic-coding-count")).toHaveTextContent(
      "注入 1 条经验",
    );
    expect(screen.getByTestId("sim-epistemic-review-count")).toHaveTextContent(
      "lessons_injected: [] (0)",
    );

    // Preset ①: All active -> active: 3 / 3, coding gets 3, review STILL 0
    fireEvent.click(screen.getByTestId("scenario-preset-epi-all-active"));
    expect(
      screen.getByTestId("epistemic-routing-active-count"),
    ).toHaveTextContent("active: 3 / 3");
    expect(screen.getByTestId("sim-epistemic-coding-count")).toHaveTextContent(
      "注入 3 条经验",
    );
    expect(screen.getByTestId("sim-epistemic-review-count")).toHaveTextContent(
      "lessons_injected: [] (0)",
    );

    // Preset ②: Candidates only -> active: 0 / 3, coding gets 0, review STILL 0
    fireEvent.click(screen.getByTestId("scenario-preset-epi-candidates-only"));
    expect(
      screen.getByTestId("epistemic-routing-active-count"),
    ).toHaveTextContent("active: 0 / 3");
    expect(screen.getByTestId("sim-epistemic-coding-count")).toHaveTextContent(
      "注入 0 条经验",
    );

    // Preset ③: Mixed -> restore 1 active, then manually activate LES-002 -> 2 active
    fireEvent.click(screen.getByTestId("scenario-preset-epi-mixed"));
    fireEvent.click(screen.getByTestId("sim-lesson-LES-002-active"));
    expect(
      screen.getByTestId("epistemic-routing-active-count"),
    ).toHaveTextContent("active: 2 / 3");
    expect(screen.getByTestId("sim-epistemic-coding-count")).toHaveTextContent(
      "注入 2 条经验",
    );
    expect(screen.getByTestId("sim-epistemic-coding-prompt")).toHaveTextContent(
      "LES-002",
    );
    expect(screen.getByTestId("sim-epistemic-review-count")).toHaveTextContent(
      "lessons_injected: [] (0)",
    );
  });

  it("Simulator 4 (Concurrency & Merge Freshness + Presets) switches deterministically across defer/allow, branches, and freshness policies", () => {
    render(<RealPolicyLabHarness initialPolicy="concurrency" />);

    // Default: same branch + overlapping paths + defer -> DEFERRED + trial_merge_verify
    expect(screen.getByTestId("sim-conc-dispatch-badge")).toHaveTextContent(
      "DEFERRED",
    );
    expect(screen.getByTestId("sim-conc-merge-badge")).toHaveTextContent(
      "merge: trial_merge_verify",
    );

    // Preset ②: disjoint paths on same branch -> PARALLEL + trial_merge_verify
    fireEvent.click(screen.getByTestId("scenario-preset-conc-disjoint-trial"));
    expect(screen.getByTestId("sim-conc-dispatch-badge")).toHaveTextContent(
      "PARALLEL",
    );
    expect(screen.getByTestId("sim-conc-merge-badge")).toHaveTextContent(
      "merge: trial_merge_verify",
    );

    // Preset ③: different branches -> PARALLEL + direct_merge
    fireEvent.click(screen.getByTestId("scenario-preset-conc-diff-branch"));
    expect(screen.getByTestId("sim-conc-dispatch-badge")).toHaveTextContent(
      "PARALLEL",
    );
    expect(screen.getByTestId("sim-conc-merge-badge")).toHaveTextContent(
      "merge: direct_merge",
    );

    // Preset ①: back to overlapping defer, then switch overlap policy to allow -> PARALLEL + merge_if_clean
    fireEvent.click(screen.getByTestId("scenario-preset-conc-defer-overlap"));
    expect(screen.getByTestId("sim-conc-dispatch-badge")).toHaveTextContent(
      "DEFERRED",
    );
    fireEvent.change(screen.getByTestId("sim-conc-overlap-policy"), {
      target: { value: "allow" },
    });
    expect(screen.getByTestId("sim-conc-dispatch-badge")).toHaveTextContent(
      "PARALLEL",
    );
    fireEvent.change(screen.getByTestId("sim-conc-freshness-policy"), {
      target: { value: "merge_if_clean" },
    });
    expect(screen.getByTestId("sim-conc-merge-badge")).toHaveTextContent(
      "merge: merge_if_clean_fast_path",
    );
  });
});
