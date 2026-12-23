# Harness Diagnostics & Git Lessons

ForgeCruise's Harness subsystem (`forgecruise/harness/`) provides continuous observability and institutional memory while preserving two strict safety invariants: **diagnostics are read-only advisories** (never mutating config or spawning autonomous PRs), and **Independent Code Review is 100% epistemically isolated from active lessons**.

## Execution Telemetry (`forgecruise/harness/telemetry.py`)

`compute_telemetry()` aggregates runtime performance from SQLite WAL records:

- **Outcome KPIs**: `total_runs`, `merged_runs`, `needs_human_runs`, `aborted_runs`.
- **Quality & Autonomy Rates**:
  - `first_pass_review_rate`: Fraction of reviewed runs passing round-0 Independent Review with zero `Blocker` and zero `Major` findings.
  - `avg_autofix_rounds`: Mean Auto-Fix iterations consumed per run.
  - `human_intervention_rate`: Fraction of runs pausing at a `Needs You` gate.
- **Stage Latency Percentiles**: Nearest-rank `P50` and `P95` durations (in milliseconds) across `coding_ms`, `review_ms`, `autofix_ms`, and `verify_ms`.

## Failure Clustering & Advisory Suggestions (`forgecruise/harness/diagnostics.py`)

`cluster_failures()` groups recurring friction points across runs and findings:

- `gate:path_boundary_violation`: Repeated escapes outside `allowed_paths` or unauthorized `protected_paths` touches.
- `gate:verify_exhausted` & `gate:circuit_breaker_tripped`: Runs exhausting `max_autofix_rounds`.
- `review:<category>`: Recurring `Blocker`/`Major` review categories (such as `security` or `correctness`).

From these clusters, latency distributions, and persisted `StructuralDiff` records (flagging architecture layer drift or recurring high blast-radius changes), `generate_suggestions()` emits deterministic `Suggestion` records (`SUG-001`, ...) containing concrete evidence, an engineering action hint, and an exact copyable CLI command.

## Evidence Brief, StructuralDiff & Live Architecture Map

To keep high-velocity AI iterations reviewable without masking real risks, `forgecruise/harness/` computes three deterministic, zero-LLM comprehension artifacts:

- **Human Decision Brief (`forgecruise/harness/evidence.py`)**: Derives `EvidenceBrief` and per-file layered `FileDiffStat` (`+N / -M`, `is_protected`, `outside_allowed`) directly from control-plane records. Every downgraded blocking finding (`refuted_by_verifier`, `refuted_by_poc`, `downgraded_out_of_scope`), inconclusive PoC, verification failure highlight, or architecture drift edge is surfaced explicitly inside **Risk & Downgrade Audit** in both Pull Request descriptions and the `Runs` view.
- **AST Structural Diff & 2-Hop Blast Radius (`forgecruise/harness/structural_diff.py`)**: Compares `base_sha` vs `head_sha` AST symbol tables and import edges (Python `ast` + deterministic TypeScript/JS export/import parsing) to highlight public signature changes, detect architecture layer drift, and calculate 1-hop / 2-hop upstream callers rendered in the `Runs` view's `Changed Files` panel.
- **Live Architecture Snapshot (`forgecruise/harness/architecture.py`)**: Scans the repository read-only to produce `ArchitectureSnapshot` (layers, LOC health, fan-in/fan-out, public symbols, and dependency violations). Exposed via `forgecruise harness arch [--project <id>] [--json]` and cached read-only at `GET /api/architecture` (rendered natively inside the `Harness` view's **Architecture Map** tab).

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
counterexample: Updating models/ without regenerating schema.d.ts breaks frontend typechecking.
source_run_id: run-001
created_at: "2026-12-21T00:00:00Z"
```

### Lesson Lifecycle

1. **Distill (`candidate`)**: Run `forgecruise lesson distill --run <RUN_ID>` to extract a draft YAML lesson from a multi-round Auto-Fix or paused run. Candidate lessons are **never** injected automatically.
2. **Curate & Activate (`active`)**: Review and refine the YAML file in Git, then run `forgecruise lesson activate <LES-ID>`. `LessonInjector` matches `active` lessons against each Spec's `kind` and `allowed_paths` during Coding and Auto-Fix rounds.
3. **Retire (`archived`)**: Run `forgecruise lesson archive <LES-ID>` when an invariant is superseded by static linters or architecture changes.

## Epistemic Isolation Invariant

If both the Coding Agent and the Independent Reviewer received the same dynamically accumulated lesson prompts, shared prompt framing could cause both agents to overlook the same subtle defect.

ForgeCruise prevents this by construction (and enforces it statically in `tests/hygiene/test_architecture_guard.py`):

- `AgentRunner.run_coding(request: CodingRequest, lessons: list[Lesson]) -> CodingResult` accepts scoped `active` lessons.
- `AgentRunner.run_review(request: ReviewRequest) -> ReviewResult` **does not accept a `lessons` parameter**, `ReviewRequest` contains no lesson fields, and every `review` timeline step records `lessons_injected: []`.
