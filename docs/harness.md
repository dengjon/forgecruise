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

Lessons capture concise, repository-specific engineering rules versioned directly in Git with optional causal attribution and lineage fields:

```yaml
id: LES-001
title: Keep FastAPI routes strictly read-only and regenerate OpenAPI schema
status: active          # candidate | active | deprecated | archived
priority: normal        # core | normal | low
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
target_categories:
  - correctness
target_cluster_keys:
  - review:correctness
```

### 4-State Lesson Lifecycle & Safe Dual-Signal Distillation

1. **Distill (`candidate`)**: Run `forgecruise lesson distill --run <RUN_ID>` to extract a draft YAML lesson from a multi-round Auto-Fix or paused run. Distillation filters out `refuted_by_verifier` and `downgraded_out_of_scope` findings before selecting the primary blocker. For local commits it redacts complete `git diff --numstat -z` records before formatting a bounded summary. It disables hooks, external diffs and text conversion, skips partial clones, and omits context when the records exceed the byte limit. Aggregate changes remain unverified. Candidate lessons are **never** injected automatically.
2. **Curate & Activate (`active`)**: Review and refine the YAML file in Git, then run `forgecruise lesson activate <LES-ID>`. `LessonInjector` ranks `active` lessons by `priority`, glob specificity, recency, and ID, and packs them greedily within `lesson_policy.max_injected_lessons` and `lesson_policy.max_injected_bytes` during Coding and Auto-Fix rounds. Use `forgecruise lesson validate <LES-ID>` to refresh `last_validated_at` on periodic review.
3. **Shadow-Retire (`deprecated`)**: Run `forgecruise lesson deprecate <LES-ID>` to stop injecting a lesson while observing subsequent matching runs for rebounds (`deprecated_rebound` vs. `deprecated_safe_to_archive`).
4. **Retire (`archived` / `promote` / `supersede`)**:
   - `forgecruise lesson archive <LES-ID>` transitions a lesson to terminal `archived`.
   - `forgecruise lesson promote <LES-ID> --to "<guardrail-ref>"` archives a lesson after graduating its invariant into a deterministic linter, test, or CI check.
   - `forgecruise lesson supersede <OLD-ID...> --by <NEW-ID>` atomically replaces one or more lessons using a crash-safe durable transaction journal (recording `superseded_by` and activating the replacement candidate by default).

### Scoped Research Negative-Lesson Distillation & Hygiene

Confirmed `falsified` research `DROP` closeouts (`forgecruise research decide <SPIKE-ID> --action drop ...`) with concrete counterexamples distill a create-only `candidate` `Lesson` via `research_outbox` + `forgecruise/ops/proposal_writer.py` (default `review_after_days: 90`, never auto-activating, and never emitted for `inconclusive` or `invalid` outcomes). Research-derived lessons carry three optional backward-compatible fields (omitted from legacy YAML when unset):

- `provenance_spec_id`: Originating research Spec ID (`SPEC_ID_PATTERN`).
- `provenance_audit_sha`: 64-hex SHA-256 of the combined research audit.
- `applicability_condition`: Bounded non-blank condition rendered inside the canonical `render_lesson_prompt_block()` UTF-8 byte budget (so both `select_lessons_within_budget` and `compute_lesson_health.prompt_bytes` measure exact bytes including the condition).

Validation enforces **all-or-none provenance**, positive `review_after_days`, and non-empty anchored non-global `path_globs` (rejecting `**`, `*`, `.`, `./`, `/*`). Before ranking, `LessonInjector.select_for_coding` additionally requires `status == active`, `superseded_by is None`, concrete non-empty `spec.allowed_paths` or `changed_files` (no match-all fallback), a valid UTC timestamp (`last_validated_at or created_at`), and explicit non-expiry (`now_utc <= anchor + timedelta(days=review_after_days)`). Like Independent Review, the 0-Lessons Research Evidence Auditor & Skeptic (`forgecruise/research/evidence_auditor.py`) never receive `specs/lessons/`.

### Lesson Health Diagnostics & Web Console Badges (`forgecruise/harness/lesson_health.py`)

`compute_lesson_health()` evaluates zero-subprocess read-only attribution metrics (`inject_runs_count`, `reviewed_inject_runs_count`, `recurrence_runs_count`, `recurrence_rate`, `prompt_bytes`, and post-deprecation rebound counts) paired with opt-in Git glob/churn audits (`collect_lesson_git_audit()`):

- CLI surfaces: `forgecruise lesson stats [--owner <handle|me>]` displays per-lesson health metrics and flags; `forgecruise lesson audit` adds Git glob coverage, code churn, overlapping glob pairs, and per-kind prompt budget simulation against `lesson_policy`.
- Web Console `Harness` view: renders `LessonHealthSummary` badges directly on each lesson row (`ineffective`, `graduation_ready`, `dormant`, `review_due`, `candidate_stale`, `deprecated_rebound`, `deprecated_safe_to_archive`, `glob_zero_match`, `glob_partial_miss`, `high_code_churn`) alongside read-only `HarnessSnapshot` suggestions—all strictly over `GET` endpoints.

## Epistemic Isolation Invariant & Decoupled Ops `LessonCurator`

If both the Coding Agent and the Independent Reviewer (or the Defect Evaluator) received the same dynamically accumulated lesson prompts, shared prompt framing could cause both agents to overlook the same subtle defect.

ForgeCruise enforces strict separation across three distinct roles:

- **Coding / Auto-Fix (`AgentRunner.run_coding`)**: Receives budgeted `active` lessons selected by `LessonInjector`.
- **0-Lessons Independent Reviewer (`AgentRunner.run_review`) & 0-Lessons Defect Evaluator (`forgecruise/ops/evaluator.py`)**: Never receive Lesson `cue`, `guidance`, or `counterexample` bodies. `ReviewRequest` contains no lesson fields, every `review` timeline step records `lessons_injected: []`, and `HarnessEvaluationBrief` carries only metadata-only `LessonGlobAudit` entries (`id`, `status`, `title`, `path_globs`, match counts).
- **Decoupled Read-Only `LessonCurator` Gardening Pass (`forgecruise/ops/lesson_curator.py`)**: An opt-in, throttled ops pass (`scripts/self_evolve_loop.py --garden-lessons`) that runs in a `0o555` isolated read-only sandbox with its own independent bounded checkpoint (`.forgecruise/state/self_evolve/garden_state.json`, <= 32 KiB, leaving `state.json` untouched). It shares locked, quota-clamped, pre-save graph-validated persistence via `forgecruise/ops/proposal_writer.py`:
  - Refinements (`edit_proposals`) and consolidations (`merge_proposals`) materialize strictly as **new `candidate` lessons** with `proposed_replaces`—never mutating or overwriting any existing `active` Lesson YAML.
  - Deprecation recommendations and conflict notes are **advisory-only** in redacted Markdown reports with shell-quoted `forgecruise lesson deprecate` commands.
  - Deterministic guardrail `graduation_spec_proposals` materialize strictly as human-gated `review_required` (`spec_approved: false`) Specs, with raw Lesson `cue`/`guidance`/`counterexample` strings scrubbed out so downstream Independent Review stays free of lesson-body leakage.
  - The evaluator saves each project's progress before gardening. A Curator failure appears in `garden_errors` and leaves that project's gardening checkpoint unchanged.
  - `--dry-run` performs strictly zero mutations (zero locks, zero state/report/YAML/Spec writes, zero fetches).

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
