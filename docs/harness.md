# Harness Diagnostics & Git Lessons

ForgeCruise's Harness subsystem (`forgecruise/harness/`) provides continuous observability and institutional memory while preserving two strict safety invariants: **diagnostics are read-only advisories** (never mutating config or spawning autonomous PRs), and **Independent Code Review is 100% epistemically isolated from active lessons**.

## Execution Telemetry (`forgecruise/harness/telemetry.py`)

`compute_telemetry()` aggregates runtime performance from SQLite WAL records:

- **Outcome KPIs**: `total_runs`, `merged_runs`, `active_runs`, `needs_human_runs`, `aborted_runs`.
- **Quality & Autonomy Rates**:
  - `first_pass_review_rate`: Fraction of reviewed runs passing round-0 Independent Review with zero `Blocker` and zero `Major` findings (tracked over `reviewed_runs_count`).
  - `avg_autofix_rounds`: Mean Auto-Fix iterations consumed per run.
  - `human_intervention_rate`: Fraction of runs that ever paused at a `Needs You` gate (tracked over `human_intervened_runs_count`).
  - `false_positive_filter_rate`: Fraction of blocking review findings refuted by the independent Skeptic Verifier (`findings_refuted_count / blocking_findings_evaluated_count`).
- **Stage Latency Percentiles**: Nearest-rank `P50` and `P95` durations (in milliseconds) across `coding_ms`, `review_ms`, `autofix_ms`, and `verify_ms`.

## Failure Clustering, Structured Incident Evidence & Advisory Suggestions (`forgecruise/harness/diagnostics.py`)

`cluster_failures()` groups recurring friction points across local runs, structured `TimelineStep` outcomes (`outcome_code`, `duration_measured`, and honest elapsed `duration_ms`), and blocking review findings:

- `gate:path_boundary_violation`: Repeated escapes outside `allowed_paths`, hard `test_integrity_mode` violations, or unauthorized `protected_paths` touches.
- `gate:circuit_breaker:<stage>` groups pauses by the last failed step, using `unknown` when none is recorded.
- `review:<category>`: Recurring `Blocker`/`Major` review categories—including `security`, `correctness`, `test_integrity` (weakened or deleted assertions audited under `test_integrity_mode: audit`), and `scope_drift` (unrelated edits surfaced under `allowed_paths_mode: advisory`).
- **Delivery Recovery Visibility vs. Defect Resolution**: Each `FailureCluster` exposes `affected_deliveries` and `merged_deliveries` (alongside `occurrence_count` and `affected_attempts`). A later merge (`merged_deliveries / affected_deliveries`) records **delivery recovery only**—showing how many affected Specs eventually landed after retry or Auto-Fix—and is explicitly distinct from whether the underlying recurring defect has been resolved. Whenever the denominator (`affected_deliveries`) is absent or zero, recovery percentages are omitted.
- **Honest Measured Step Effort**: `measured_ms` accumulates elapsed duration strictly across steps with `duration_measured: true` (`measured_count`). Legacy or unmeasured steps (`measured_count == 0`) are displayed as `Unmeasured` rather than fabricating a misleading `0s`.
- **Bounded Failing-Attempt Evidence & Scoped Drill-Down**: `latest_evidence` carries bounded, redacted `ClusterEvidence` records (`run_id`, `spec_id`, `project_id`, `step_id`, `step_kind`, `outcome_code`, `round_num`, `summary`, `excerpt`, `duration_ms`, `duration_measured`, `occurred_at`). Both `forgecruise harness diagnose --json` and `GET /api/harness` emit the identical `HarnessSnapshot` contract.

In the read-only Web Console's `Harness` view, `OverviewResponse` aggregate policy badges (`allowed_paths_mode`: `hard`/`advisory`/`mixed`; `test_integrity_mode`: `audit`/`hard`/`off`/`mixed`) sit above the KPI strip. Each failure cluster card surfaces delivery recovery counts (explicitly distinguishing later merge from underlying defect resolution), measured effort with sample counts (`Unmeasured` when `measured_count == 0`), safe plain-text previews of redacted `latest_evidence` excerpts (zero raw HTML), and a direct failing-attempt drill-down button (`Inspect <run_id>`) that navigates into `Runs` while preserving `project_id` over strictly `GET`-only requests. `test_integrity` and `scope_drift` diagnostic clusters are highlighted distinctly with shell-quoted inspection CLI commands (`forgecruise spec show ...` or `forgecruise harness diagnose`).

From these clusters and run history, `generate_suggestions()` emits deterministic `Suggestion` records (`SUG-001`, ...) containing concrete evidence, an engineering action hint, resolution state (`resolved`), and an exact copyable CLI command (including `-p <project_id>` in multi-project mode).

## Git-Persisted Engineering Lessons (`specs/lessons/<LES-ID>.yaml`)

Lessons capture concise, repository-specific engineering rules versioned directly in Git:

```yaml
id: LES-001
title: Keep FastAPI routes strictly read-only and regenerate OpenAPI schema
status: active          # candidate | active | archived
applies_to_kinds:
  - feat
  - fix
  - refactor
  - perf
path_globs:
  - forgecruise/api/**
  - web/src/api/**
cue: Changing Pydantic response models or FastAPI route signatures
guidance: Expose GET and SSE endpoints only, and regenerate web/src/api/schema.d.ts in the same change.
counterexample: Updating models.py without regenerating schema.d.ts breaks frontend typechecking.
source_run_id: run-001
created_at: "2026-12-21T00:00:00Z"
```

### Lesson Lifecycle

1. **Distill (`candidate`)**: Run `forgecruise lesson distill --run <RUN_ID>` to extract a draft YAML lesson from a multi-round Auto-Fix or paused run. Candidate lessons are **never** injected automatically.
2. **Curate & Activate (`active`)**: Review and refine the YAML file in Git, then run `forgecruise lesson activate <LES-ID>`. `LessonInjector` matches `active` lessons against each Spec's `kind` and `allowed_paths` during Coding and Auto-Fix rounds.
3. **Retire (`archived`)**: Run `forgecruise lesson archive <LES-ID>` when an invariant is superseded by static linters or architecture changes.

## Epistemic Isolation Invariant

If both the Coding Agent and the Independent Reviewer received the same dynamically accumulated lesson prompts, shared prompt framing could cause both agents to overlook the same subtle defect.

ForgeCruise prevents this by construction:

- `AgentRunner.run_coding(request: CodingRequest, lessons: list[Lesson]) -> CodingResult` accepts scoped `active` lessons.
- `AgentRunner.run_review(request: ReviewRequest) -> ReviewResult` **does not accept a `lessons` parameter**, `ReviewRequest` contains no lesson fields, and every `review` timeline step records `lessons_injected: []`.

## Blinded Offline Review Evaluation (`forgecruise/harness/review_eval.py`)

Benchmark independent review changes empirically against fixed defect and clean-control suites using `forgecruise harness eval` (without touching top-level `forgecruise review <ID> --worktree <dir>` or mutating any policy/prompt configuration):

```bash
# Execute a blinded offline suite (works standalone without .forgecruise/config.yaml) and save a baseline
forgecruise harness eval --suite tests/fixtures/review_eval --runner mock --out baseline.json --json

# Compare a candidate runner/model/policy against a saved baseline (exits 1 on regression)
forgecruise harness eval --suite tests/fixtures/review_eval --runner codex --model gpt-5-codex \
  --baseline baseline.json --json
```

Key evaluation guarantees:

- **0-Lessons & 0-Oracle Blinding**: Each fixture is materialized into a clean, hook-disabled temporary Git repository pinned at `base_sha..head_sha` (`include_working_tree=False`) with zero lessons, zero oracle identifiers/invariants, and zero future fix commits visible to the reviewer. Headless reviewers only (`orca` is rejected with exit code `2`).
- **Explicit Outcome Separation**: A `COMPLETE` review counts as `complete_zero_finding_pass` only when it has no active findings of any severity. Even a minor or nit counts as `complete_with_findings`. Reports track `INCOMPLETE`, `FAILED`, and `SKIPPED` separately. Prior blockers preserved after a failed or incomplete audit earn no detection credit.
- **Deterministic `--baseline` A/B Diffs**: `compare_eval_reports()` compares blocker recall, precision, false-refutation rate, unresolved ledger escape rate, clean-control false positives, `incomplete_rate`, `failed_rate`, `skipped_rate`, and call/latency budgets across overall and sliced dimensions (`risk_class`, `diff_size_bucket`, `runner`, `model`, `policy_profile`). `--baseline` accepts both `--out` report JSON files and captured `--json` CLI envelopes. For older v1 reports that grouped failures with incomplete reviews, the evaluator rebuilds all slices from `case_results`.
