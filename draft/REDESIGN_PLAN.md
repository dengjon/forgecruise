# ForgeCruise — First-Principles Redesign & Master Implementation Plan

> **Notice to the Implementing Agent**
> This document (`draft/REDESIGN_PLAN.md`) is the authoritative specification for rebuilding **ForgeCruise** from scratch on the current branch.
> Follow all architectural boundaries, anti-goals, aesthetic standards, and staged verification gates below. Commit and push cleanly at the end of each stage (`Stage 1` through `Stage 6`). In **Stage 6**, after the entire system, test suite, documentation, offline visual showcase, and CI pipeline are verified end-to-end, **remove the entire `draft/` directory** so the repository finishes in a clean, production-grade state.

---

## 1. Vision & First-Principles Philosophy

**ForgeCruise** is a self-hosted, GitHub-first autonomous software engineering engine.

1. **Engineers own intent and boundaries; Agents own execution.**
   An engineer writes and persists a concise Markdown + YAML `Spec` contract (`specs/active/<ID>-<slug>/spec.md`) and marks it `ready`. From there, ForgeCruise autonomously claims an isolated `git worktree`, runs a Coding Agent to open/update a Pull Request, dispatches an unbiased read-only Independent Reviewer, performs bounded auto-fixes (`<= 2` rounds), runs deterministic verification, and drives the PR to merge.
2. **Minimal Human-in-the-Loop (`Needs You` only when high-leverage).**
   Routine specs flow without human intervention until protected-branch merge. Humans are interrupted **only** at four high-leverage gates:
   - `spec_review_required`: High-impact changes (`kind: feat` or explicit `spec_review: true`) awaiting upfront spec sign-off before spending agent tokens.
   - `path_boundary_violation`: Agent diff touched `protected_paths` without explicit authorization or escaped `allowed_paths`.
   - `circuit_breaker_tripped`: Review or verification still failing after `max_autofix_rounds` (default `2`), or unresolvable Git conflict.
   - `awaiting_pr_approval`: All verification checks and AI review passed (`0 Blocker / 0 Major`), awaiting native human PR approval on a protected branch (`main`, `release/*`).
3. **Single Mutation Surface, Read-Only Precision Web Console.**
   All state-changing actions happen through **Git, CLI (`forgecruise ...`), and native GitHub PRs**. The Web frontend (`web/`) is a **100% read-only, real-time interactive engineering console** (live SSE, zero login forms, zero CRUD dual-write bugs, zero `412` form conflicts), displaying exact copyable CLI commands and PR links whenever human action is needed.
4. **Harness Autonomous Evolution (Diagnose · Advise · Persist Lessons).**
   During runtime, ForgeCruise records structured execution telemetry, automatically clusters recurring failures and latency bottlenecks, surfaces actionable **Improvement Suggestions**, and manages a Git-tracked **Lessons** knowledge base (`specs/lessons/*.yaml`) that injects scoped guidance into Coding/Auto-Fix runs while keeping the Independent Reviewer 100% epistemically isolated.

---

## 2. Explicit Anti-Goals (Deleted Early-Stage Low-Value Designs)

Do **NOT** carry over or re-introduce any of the following legacy or premature mechanisms:

1. **No `src/forgecruise` wrapper directory**: Place the Python package directly at repository root (`forgecruise/`, flat layout like FastAPI and Pydantic) so filesystem paths map `1:1` to `import forgecruise.*`.
2. **No multi-layer `Plan → Revision → Clause → Node DAG → Candidate → Ed25519 Bundle` model**: `1 Spec = 1 Isolated Git Worktree & 1 Pull Request`. Multi-part features compose simply via `target_branch` and `depends_on`.
3. **No dual-layer `work_branch` roll-up train state machine**: A Spec simply targets a Git branch (`target_branch: main` or `target_branch: feat/...`). Do not build child-PR counters or automatic two-stage roll-up PR state machines.
4. **No heuristic `<= 3 files` auto-expand or mid-run Spec self-mutation**: Spec files are immutable execution inputs. Enforce optional `allowed_paths` + hard `protected_paths`; pause as `Needs You` (`path_boundary_violation`) if exceeded.
5. **No pre-dispatch 3-tier Glob overlap collision matrix (`CRITICAL/QUEUE/INFO`) or path-lock scheduler**: Rely on explicit `depends_on`, global `max_concurrent_runs`, and real Git merge/rebase checks.
6. **No second patch-replay verification worktree**: Do not extract `git diff` patches into a second cold worktree. Instead, the Python control plane validates `protected_paths` and `allowed_paths` via `git diff <base_sha>` directly inside the isolated task worktree and executes `verify_cmd` with `-c core.hooksPath=/dev/null` and sanitized environment variables.
7. **No distributed `lease_epoch` fencing algebra**: Single-writer local orchestrator process managing SQLite (WAL) + in-process worker tasks + startup reconciliation of interrupted runs.
8. **No custom `httpx` GitHub REST protocol stack**: Implement `GitHubCLIAdapter` as a clean, typed thin wrapper around the official `gh` CLI (`gh pr create / view / checks / comment / merge --json`), tested deterministically via offline subprocess fixtures.
9. **No cross-language Python Wheel SPA asset bundling or early `release.yml`**: FastAPI mounts `web/dist` directly from disk when present. Focus GitHub Actions exclusively on fast, zero-secret verification (`.github/workflows/ci.yml`).
10. **No 5 hardcoded templates or `SPIKE promote/drop` state machine**: Use **one unified Spec Contract schema** with a semantic `kind` tag (`feat | fix | refactor | perf`) and an orthogonal `spec_review: bool` flag.
11. **No `@xyflow/react` `Topology` 4th tab**: Keep the Web Console tightly focused on **three high-density views (`Board` · `Runs` · `Harness`)**, rendering upstream/downstream `depends_on` navigation pills inline on cards and inside the slide-over detail drawer.
12. **No Harness self-modifying config/code executors**: Harness produces **Telemetry Diagnostics + Structured Improvement Suggestions (read-only advisor)** and manages **Git-persisted `Lessons` (`candidate | active | archived`)**. Do not build auto-config mutation ledgers or self-spawning code PR bots.
13. **Zero legacy version/milestone codes**: Purge all `v1`, `v2`, `0.3`, `0.5`, `S0–S5`, `R01–R18`, `T01–T18`, `M1–M8`, `D1–D8`, `C01–C06`, and `PlanFerry` identifiers across code, API routes (use `/api/*`), UI, and documentation.

---

## 3. Target Repository Layout

```text
forgecruise/
├── README.md                       # 100% English: Product thesis, architecture diagram, quickstart, CLI & Web tour
├── AGENTS.md                       # Clean contributor & coding-agent guidelines aligned with this architecture
├── LICENSE                         # MIT License (preserve existing license)
├── .gitignore                      # Python, Node, Vite, SQLite, local runtime state (.forgecruise/state/)
├── pyproject.toml                  # Python >=3.12, hatchling/setuptools flat `forgecruise` package, ruff, mypy, pytest
├── .github/
│   └── workflows/
│       └── ci.yml                  # Fast zero-secret GitHub Actions CI (Backend + OpenAPI/Web + Hygiene)
├── docs/                           # 100% English technical documentation (concept-oriented)
│   ├── overview.md                 # First principles, core mental model & system boundaries
│   ├── workflow.md                 # Unified Spec contract, autonomy gates, path guards & PR lifecycle
│   ├── architecture.md             # Single-writer orchestrator, SQLite WAL, worktree sandbox & adapter protocols
│   ├── harness.md                  # Diagnostics, advisory suggestions, Git lessons & Reviewer isolation
│   ├── cli-and-config.md           # CLI reference (`forgecruise ...`) & `.forgecruise/config.yaml`
│   └── extending.md                # Customizing AgentRunner, GitHostAdapter, SpecStore & WorkspaceSandbox
├── human/                          # 100% Chinese engineer playbook & offline interactive showcase
│   ├── README.md                   # 工程师导览：第一性原理设计哲学与核心减法取舍
│   ├── workflow-guide.md           # 实战工作流手册：如何写好一份 Spec 与四个 Needs You 介入节点
│   ├── codebase-map.md             # 架构与源码地图：模块职责、状态跃迁与扩展点索引
│   ├── harness-evolution.md        # Harness 自演进详解：遥测诊断、改进建议与仓内经验落盘机制
│   └── showcase.html               # 零外部依赖单文件离线可视化展板（双击直开，亮/暗双主题，四大交互模块）
├── specs/                          # Default in-repo Git-native Spec & Lesson workspace (sample dogfooding items)
│   ├── active/                     # Active contracts: `specs/active/<ID>-<slug>/spec.md`
│   ├── archive/                    # Completed/closed contracts: `specs/archive/<ID>-<slug>/spec.md`
│   └── lessons/                    # Git-tracked lessons: `specs/lessons/<LES-ID>.yaml`
├── forgecruise/                    # Flat top-level Python 3.12 package (`import forgecruise.*`)
│   ├── __init__.py
│   ├── config.py                   # `.forgecruise/config.yaml` Pydantic schema & loader
│   ├── models.py                   # Canonical Pydantic v2 domain models & enums
│   ├── ports.py                    # Extensibility protocols: SpecStore, WorkspaceSandbox, AgentRunner, GitHostAdapter
│   ├── specs.py                    # Markdown+YAML frontmatter parser, validator & `FilesystemSpecStore`
│   ├── workspace.py                # `GitWorktreeSandbox`, hook disabling, env sanitization & path boundary verifier
│   ├── store.py                    # Single-writer SQLite (WAL) runtime store, event ledger & SSE pub/sub broker
│   ├── engine.py                   # Workflow state machine, dependency gating, bounded autofix & startup recovery
│   ├── runners/
│   │   ├── __init__.py
│   │   ├── mock.py                 # Deterministic zero-token `MockRunner` (configurable pass/fail/autofix scenarios)
│   │   └── codex.py                # `CodexRunner` subprocess CLI adapter (`codex exec --json`)
│   ├── hosts/
│   │   ├── __init__.py
│   │   ├── local.py                # `LocalGitAdapter` simulating branch PRs, checks, approvals & squash merge offline
│   │   └── github.py               # `GitHubCLIAdapter` wrapping `gh pr ... --json`
│   ├── harness/
│   │   ├── __init__.py
│   │   ├── telemetry.py            # Run metrics & event aggregation
│   │   ├── diagnostics.py          # Failure clustering, latency bottleneck detection & structured `Suggestion` advisor
│   │   └── lessons.py              # Lesson YAML store, candidate distillation, lifecycle & Reviewer-isolated injector
│   ├── api/
│   │   ├── __init__.py
│   │   └── app.py                  # Read-only FastAPI `/api/*` + `/api/events` SSE + optional `web/dist` static mount
│   └── cli/
│       ├── __init__.py
│       └── main.py                 # `Typer` + `Rich` CLI with `--json` output across all commands
├── web/                            # 100% English Read-Only 3-View Engineering Console
│   ├── index.html
│   ├── package.json                # React 19, TypeScript, Vite, Tailwind CSS v4, lucide-react, openapi-typescript, vitest
│   ├── package-lock.json
│   ├── tsconfig.json
│   ├── vite.config.ts
│   ├── scripts/
│   │   └── export_openapi.py       # Exports FastAPI OpenAPI JSON for `openapi-typescript`
│   └── src/
│       ├── main.tsx
│       ├── App.tsx                 # Top command header, live SSE indicator, Light/Dark toggle, 3-view switcher
│       ├── index.css               # Tailwind v4 + Geist/Linear precision design tokens (Light & Dark variables)
│       ├── api/
│       │   ├── schema.d.ts         # Auto-generated OpenAPI TypeScript definitions
│       │   └── client.ts           # Typed read-only fetch & SSE subscription hook
│       ├── views/
│       │   ├── BoardView.tsx       # `Needs You` callout banner + 5-column Spec flow lanes + dependency pills
│       │   ├── RunsView.tsx        # Multi-round Coding → Review → Auto-Fix → Verify timeline, findings & diff/logs
│       │   └── HarnessView.tsx     # KPI strip, Diagnostic & Suggestion cards, Reviewer-isolated Lessons catalog
│       └── components/
│           ├── SpecDrawer.tsx      # Slide-over Spec contract markdown, upstream/downstream links & CLI action copy
│           ├── CopyCommand.tsx     # 1-click monospace CLI command copy bar
│           └── StatusBadge.tsx     # High-signal semantic status & kind pills
└── tests/
    ├── conftest.py                 # Isolated temporary Git repo & SQLite workspace fixtures
    ├── unit/
    │   ├── test_specs_and_config.py
    │   ├── test_path_guards.py
    │   └── test_harness_and_lessons.py
    ├── integration/
    │   ├── test_workflow_lifecycle.py
    │   ├── test_api_and_sse.py
    │   └── test_cli.py
    ├── adapters/
    │   ├── test_github_cli_adapter.py
    │   └── test_codex_runner.py
    └── hygiene/
        └── test_repo_hygiene.py    # Enforces OpenAPI sync, zero legacy tags, zero external URLs in showcase.html
```

---

## 4. Core Domain Specifications & Invariants

### 4.1 Project Configuration (`.forgecruise/config.yaml`)

Runtime state lives in `.forgecruise/state/` (gitignored), keeping the working tree clean while `.forgecruise/config.yaml` can be versioned in Git:

```yaml
project_name: forgecruise
default_branch: main
protected_branches:
  - main
  - master
  - "release/*"
protected_paths:
  - tests/
  - .github/
  - .forgecruise/
default_verify_cmd: "pytest -q"
max_concurrent_runs: 2
max_autofix_rounds: 2
spec_dir: specs
runner: mock          # mock | codex
host: local           # local | github
```

### 4.2 Unified Spec Contract (`specs/active/<ID>-<slug>/spec.md`)

One unified format for all tasks—no per-type rigid template validators:

```markdown
---
id: FEAT-001
title: Add structured run timeline endpoint
kind: feat                  # feat | fix | refactor | perf
status: draft               # draft | review_required | ready | active | needs_human | merged | closed
target_branch: main
depends_on: []              # e.g. ["FIX-001"]
spec_review: true           # defaults to true for kind=feat, false otherwise
allowed_paths:              # optional; empty list means unrestricted outside protected_paths
  - forgecruise/api/
  - forgecruise/models.py
authorized_protected_paths: []  # explicit human opt-in for specific files under protected_paths
verify_cmd: null            # optional override for default_verify_cmd
---

## Goal
Describe the engineering problem and intended outcome concisely.

## Scope & Non-Goals
- In scope: ...
- Out of scope: ...

## Acceptance Criteria
- [ ] Criterion 1
- [ ] Criterion 2
```

### 4.3 Execution State Machine & Guardrails

```text
  [draft]
     │  `forgecruise spec ready <ID>`
     ▼
  (spec_review == true && not spec_approved?) ──Yes──► [review_required] (Needs You #1)
     │ No                                                     │ `forgecruise spec approve <ID>`
     ▼                                                        ▼
  [ready] ◄───────────────────────────────────────────────────┘
     │  Dispatcher claims when all `depends_on` are `merged` & slot free
     ▼
  [coding]  (Isolated git worktree + active scoped Lessons injected)
     │  ──► Touched unauthorized protected_paths or outside allowed_paths ──► [needs_human] (Needs You #2)
     │  Clean commit & PR opened/updated via GitHostAdapter
     ▼
  [in_review]  (Fresh read-only Independent Reviewer · ZERO Lessons injected)
     │  ──► Blocker/Major found & round < max_autofix_rounds ──► [auto_fixing] ──► [in_review]
     │  ──► Blocker/Major found & round >= max_autofix_rounds ─► [needs_human] (Needs You #3)
     │  0 Blocker & 0 Major
     ▼
  [verifying]  (Control plane re-checks path boundaries + runs `verify_cmd` with hooks disabled + checks host CI)
     │  ──► Failed & round < max_autofix_rounds ──► [auto_fixing]
     │  ──► Failed & round >= max_autofix_rounds ─► [needs_human] (Needs You #3)
     │  All checks green
     ▼
  (target_branch matches protected_branches && !pr_human_approved?)
     ├──Yes──► [needs_human] (Needs You #4: awaiting_pr_approval) ──(PR approved)──┐
     │ No                                                                          │
     ▼                                                                             ▼
  [merging] ──(GitHostAdapter squash-merges & moves spec to specs/archive/)──► [merged]
```

**Non-Negotiable Runtime Invariants**:
1. **Spec Immutability During Active Run**: Never auto-edit `spec.md` frontmatter to widen `allowed_paths`.
2. **Hook & Env Sanitization**: Every `git` subprocess run by `WorkspaceSandbox` passes `-c core.hooksPath=/dev/null`, and every agent/verify subprocess strips sensitive host tokens (`GH_TOKEN`, `GITHUB_TOKEN`, SSH agent sockets if untrusted) according to a minimal environment whitelist.
3. **Control-Plane Truth**: Never trust an LLM's claim that tests passed or paths are clean. Always inspect `git status --porcelain`, `git diff --name-only <base_sha>...HEAD`, and the real `verify_cmd` exit code from Python.
4. **Startup Crash Recovery**: On daemon/CLI startup, any run left in transient in-flight states (`coding`, `in_review`, `auto_fixing`, `verifying`, `merging`) from an interrupted process is reconciled against existing PR/branch state and reset safely to `ready` or `needs_human` with an audit event.

### 4.4 Harness Diagnostics, Suggestions & Reviewer-Isolated Lessons

1. **Telemetry & Diagnostics (`forgecruise/harness/`)**:
   - Computes: `total_runs`, `merged_runs`, `first_pass_review_rate`, `avg_autofix_rounds`, `human_intervention_rate`, and stage durations (`P50` / `P95` for `coding_ms`, `review_ms`, `autofix_ms`, `verify_ms`).
   - Clusters recurring failures (e.g., repeated `verify_failed` on the same path prefix, repeated `path_boundary_violation`, high `Blocker` review categories, slow `verify_cmd` P95) and generates deterministic read-only **`Suggestion`** records (`id`, `category`, `severity`, `title`, `evidence`, `action_hint`, `cli_command`).
2. **Git-Persisted Lessons (`specs/lessons/<LES-ID>.yaml`)**:
   - Schema:
     ```yaml
     id: LES-001
     title: Keep FastAPI routes strictly read-only and regenerate OpenAPI schema
     status: active          # candidate | active | archived
     applies_to_kinds: [feat, fix, refactor, perf]
     path_globs: ["forgecruise/api/**", "web/src/api/**"]
     cue: Changing Pydantic response models or FastAPI route signatures
     guidance: Export OpenAPI schema and regenerate web/src/api/schema.d.ts in the same change.
     counterexample: Updating models.py without regenerating schema.d.ts breaks frontend typecheck.
     source_run_id: run-001
     created_at: "2026-12-21T00:00:00Z"
     ```
   - **Epistemic Isolation Invariant**: `AgentRunner.run_coding(request)` accepts `lessons: list[Lesson]`; `AgentRunner.run_review(request)` **does not even accept a `lessons` parameter** in its method signature and system prompt builder, guaranteeing by construction that active lessons never bias independent code review.

### 4.5 CLI Command Surface (`forgecruise`)

All commands support `--json` with deterministic exit codes (`0` success, `1` validation/gate failure, `2` usage/config error):

- `forgecruise init [--path .]` — Initialize `.forgecruise/config.yaml` and `specs/{active,archive,lessons}`.
- `forgecruise doctor` — Check Python, Git, optional `gh` / `codex` availability, and config validity.
- `forgecruise spec list | show <ID> | new <kind> <slug> | check <ID> | ready <ID> | approve <ID>` — Authoring and entry-gate lifecycle.
- `forgecruise run once [--spec <ID>] | daemon [--interval 5] | status | retry <ID> | abort <ID>` — Drive orchestration synchronously or continuously.
- `forgecruise pr approve <ID>` — Approve a pending PR in `local` host mode (or delegate to `gh pr review --approve` in `github` mode) to clear `awaiting_pr_approval`.
- `forgecruise harness report | diagnose` — View metrics, failure clusters, and advisory improvement suggestions.
- `forgecruise lesson list | distill [--run <RUN_ID>] | activate <LES_ID> | archive <LES_ID>` — Manage engineering lessons.
- `forgecruise serve [--host 127.0.0.1] [--port 8787] [--demo-workspace]` — Start the read-only FastAPI + SSE server (serving `web/dist` if built; `--demo-workspace` spins up a realistic temporary repository populated with specs across all lifecycle states, multi-round runs, `Needs You` gates, lessons, and diagnostics so engineers can explore the live Web UI immediately without touching real repo state).

---

## 5. Visual Design & Documentation Standards

### 5.1 Precision Minimalist Aesthetic (`web/` & `human/showcase.html`)

- **Reference Standard**: Linear, Vercel, Stripe Docs, Geist Design System.
- **Dual Theme**: First-class **Light** and **Dark** themes with crisp `1px` structural hairlines (`#e4e4e7` light / `#27272a` dark), flat tonal surface hierarchy (`#ffffff` & `#fafafa` light / `#09090b` & `#121215` dark), subtle `6px–8px` border radii, zero muddy drop shadows, and **zero purple/neon AI gradients**.
- **Typography**: Clean geometric sans (`Inter`, `-apple-system`, system-ui) paired with monospace (`JetBrains Mono`, `ui-monospace`) for all Spec IDs, Run IDs, commit SHAs, branch names, file globs, durations, and CLI commands.
- **Semantic Color Restraint**:
  - Neutral Zinc/Slate for 90% of chrome and text hierarchy.
  - **Blue (`#2563eb` / `#60a5fa`)**: Active autonomous execution (`coding`, `in_review`, `verifying`).
  - **Amber (`#d97706` / `#fbbf24`)**: `Needs You` human gate or active `auto_fixing` round.
  - **Emerald (`#059669` / `#34d399`)**: Verified green, `merged`, active lesson.
  - **Rose (`#e11d48` / `#fb7185`)**: Circuit breaker tripped, path boundary violation, failed check.

### 5.2 Language & Documentation Separation

1. **`README.md`, `docs/*.md`, and `web/` UI — 100% Pure English**:
   - Written in crisp, idiomatic international open-source English.
   - `README.md` must look like a flagship modern engineering project: sharp value proposition, clean Mermaid architecture & lifecycle diagrams, design principles table, quickstart (`init` → `spec new` → `run once` → `serve`), Harness overview, and links to `docs/` and `human/` (for Chinese readers).
2. **`human/*.md` and `human/showcase.html` — 100% Pure Chinese**:
   - Written natively for Chinese engineers (not a mechanical translation of `docs/`), focusing on **why** each architectural decision was made from first principles, daily operation workflows, codebase navigation, and Harness mechanics.
   - **`human/showcase.html`**:
     - Single standalone HTML file (`< 250 KB`), **zero external HTTP/HTTPS dependencies** (no CDN scripts, no Google Fonts links, no external images—100% air-gapped `file://` compatible).
     - Includes Light/Dark theme switch and **4 rich interactive tabs**:
       1. **工作流动态沙盘** (Step-by-step interactive simulator across routine zero-touch merge, `spec_review` gate, 2-round Auto-Fix repair, circuit-breaker pause, and protected-branch merge approval);
       2. **分层架构与源码地图** (Clickable architecture diagram drilling down into `forgecruise/*` and `web/src/*` responsibilities, invariants, and extension protocols);
       3. **分级自治与安全边界矩阵** (Interactive explorer comparing `spec_review`, `allowed_paths`, `protected_paths`, hook disabling, and read-only Web console boundaries);
       4. **Harness 诊断与经验闭环** (Interactive visual trace showing runtime telemetry → diagnostic suggestions → `specs/lessons/` lifecycle & Reviewer isolation).

---

## 6. Staged Implementation & Acceptance Plan

Execute the rebuild across **6 sequential stages**. After completing each stage and verifying **all** of its acceptance checks, create a clean commit (`/usr/bin/git`, surgical `git add`, `<type>: <imperative subject>`, no heredocs) and push to `origin` on the current branch.

### Stage 1 — Clean-Slate Foundation, Domain Kernel & SQLite Store

- **Implementation Tasks**:
  1. Remove legacy directories and files: `src/`, `docker/`, `requirements/`, `tools/`, `PROVENANCE.md`, `.github/master-protection.json`, `.github/workflows/offline.yml`, old `docs/*`, old `tests/*`, and old `web/` sources.
  2. Set up clean `pyproject.toml` (Python `>=3.12`, dependencies: `fastapi`, `uvicorn`, `pydantic>=2.7`, `typer`, `rich`, `pyyaml`; dev: `pytest`, `ruff`, `mypy`, `httpx`), `.gitignore`, and a rewritten concise `AGENTS.md`.
  3. Implement `forgecruise/config.py`, `forgecruise/models.py`, `forgecruise/ports.py`, `forgecruise/specs.py` (Markdown+YAML frontmatter parser/writer & `FilesystemSpecStore`), and `forgecruise/store.py` (SQLite WAL tables for specs index, runs, timeline steps, review findings, events, and async SSE subscriber queues).
  4. Write unit tests in `tests/unit/test_specs_and_config.py`.
- **Acceptance Criteria**:
  - Editable install succeeds in `.venv` (`pip install -e ".[dev]"` or `uv pip install -e ".[dev]"`).
  - `ruff check forgecruise tests` and `ruff format --check forgecruise tests` pass with 0 warnings.
  - `mypy forgecruise` passes cleanly.
  - `pytest -q tests/unit` passes 100%.
- **Commit & Push**: `refactor: bootstrap flat domain kernel and sqlite wal store`

### Stage 2 — Worktree Sandbox, Adapters & Workflow State Machine

- **Implementation Tasks**:
  1. Implement `forgecruise/workspace.py` (`GitWorktreeSandbox`: isolated branch worktrees, `-c core.hooksPath=/dev/null`, env sanitization, deterministic `allowed_paths` & `protected_paths` diff verifier, control-plane `verify_cmd` runner).
  2. Implement `forgecruise/hosts/local.py` (`LocalGitAdapter`: local branch PR tracking, status checks, PR approval flag, fast-forward/squash merge into target branch) and `forgecruise/hosts/github.py` (`GitHubCLIAdapter`: typed `gh pr` JSON wrapper).
  3. Implement `forgecruise/runners/mock.py` (`MockRunner`: deterministic file edits, scripted multi-round review findings & autofix convergence, boundary-violation simulation) and `forgecruise/runners/codex.py` (`CodexRunner`: `codex exec --json` subprocess runner with coding vs Reviewer-isolated prompt builders).
  4. Implement `forgecruise/engine.py` (full state machine transitions, `depends_on` resolution, bounded 2-round autofix, 4 `Needs You` gates, Spec archival on merge, and startup interrupted-run reconciliation).
  5. Write tests in `tests/unit/test_path_guards.py`, `tests/integration/test_workflow_lifecycle.py`, `tests/adapters/test_github_cli_adapter.py`, and `tests/adapters/test_codex_runner.py`.
- **Acceptance Criteria**:
  - End-to-end integration tests verify: ① zero-touch merge on non-protected branch, ② `spec_review` pause & approval, ③ 1-round Blocker finding → Auto-Fix → clean re-review → merge, ④ 2-round exhaustion → `circuit_breaker_tripped`, ⑤ unauthorized edit to `tests/` → `path_boundary_violation`, ⑥ protected branch `main` pause (`awaiting_pr_approval`) → PR approve → merge & archive, ⑦ `depends_on` ordering, and ⑧ startup recovery of an interrupted run.
  - Offline subprocess mock tests verify `GitHubCLIAdapter` and `CodexRunner` command construction, JSON parsing, error handling, and Reviewer lesson-exclusion invariant.
  - `ruff check`, `ruff format --check`, `mypy`, and `pytest -q` all pass.
- **Commit & Push**: `feat: implement worktree sandbox, adapters, and workflow engine`

### Stage 3 — Harness Diagnostics, Git Lessons, CLI & Read-Only API

- **Implementation Tasks**:
  1. Implement `forgecruise/harness/telemetry.py`, `forgecruise/harness/diagnostics.py` (KPI aggregation, failure/latency clustering, deterministic `Suggestion` generator), and `forgecruise/harness/lessons.py` (`specs/lessons/*.yaml` persistence, candidate distillation from autofix runs, `activate`/`archive`, and `LessonInjector` wired exclusively into `engine` coding/autofix steps).
  2. Implement `forgecruise/api/app.py` (strictly read-only `/api/health`, `/api/overview`, `/api/specs`, `/api/specs/{spec_id}`, `/api/runs`, `/api/runs/{run_id}`, `/api/harness`, `/api/events` SSE, plus static SPA serving when `web/dist` exists).
  3. Implement `forgecruise/cli/main.py` (`init`, `doctor`, `spec`, `run`, `pr`, `harness`, `lesson`, `serve --demo-workspace`, all supporting `--json`).
  4. Populate clean initial dogfooding/example records under `specs/` (`specs/active/`, `specs/archive/`, `specs/lessons/`).
  5. Write tests in `tests/unit/test_harness_and_lessons.py`, `tests/integration/test_api_and_sse.py`, and `tests/integration/test_cli.py`.
- **Acceptance Criteria**:
  - Test asserts FastAPI OpenAPI schema registers **zero** `POST`, `PUT`, `PATCH`, or `DELETE` routes under `/api/*`.
  - Test asserts `LessonInjector` injects matching `active` lessons into coding/autofix prompts, skips `candidate`/`archived` lessons, and never passes lessons to `run_review`.
  - CLI `--json` contract tests and SSE live event streaming tests pass 100%.
  - `ruff check`, `ruff format --check`, `mypy`, and `pytest -q` all pass.
- **Commit & Push**: `feat: add harness advisor, git lessons, cli, and read-only api`

### Stage 4 — 3-View Precision Web Engineering Console (`web/`)

- **Implementation Tasks**:
  1. Scaffold `web/` with React 19, TypeScript, Vite, Tailwind CSS v4, `lucide-react`, `openapi-typescript`, and `vitest` + `@testing-library/react` (or Playwright smoke).
  2. Create `web/scripts/export_openapi.py` and `npm run generate` to generate `web/src/api/schema.d.ts` directly from `forgecruise.api.app`.
  3. Design `web/src/index.css` with Geist/Linear precision Light & Dark theme tokens and build the **3-View Console** (`BoardView`, `RunsView`, `HarnessView`), `SpecDrawer` (with inline `depends_on` pills and Markdown contract rendering), `CopyCommand` bar, and live SSE auto-refresh indicator.
  4. Add frontend component/view tests verifying all 3 views, `Needs You` CLI copy callouts, `depends_on` navigation, and Light/Dark toggle.
- **Acceptance Criteria**:
  - `(cd web && npm run generate)` succeeds with zero uncommitted diff on `web/src/api/schema.d.ts`.
  - `(cd web && npm run build)` (`tsc --noEmit && vite build`) succeeds cleanly.
  - `(cd web && npm test)` passes 100%.
  - `forgecruise serve --demo-workspace` serves the compiled SPA and `/api/*` endpoints cleanly over HTTP.
- **Commit & Push**: `feat: build three-view precision web engineering console`

### Stage 5 — Bilingual Documentation Separation, Offline Showcase & GitHub CI

- **Implementation Tasks**:
  1. Write 100% pure English `README.md` and `docs/{overview,workflow,architecture,harness,cli-and-config,extending}.md`.
  2. Write 100% pure Chinese `human/{README,workflow-guide,codebase-map,harness-evolution}.md`.
  3. Craft `human/showcase.html` (100% pure Chinese, single self-contained HTML `< 250 KB`, zero external URLs, Light & Dark theme toggle, all 4 interactive modules: 动态工作流沙盘、分层架构与源码下钻地图、分级自治与安全边界矩阵、Harness 诊断与经验闭环).
  4. Configure `.github/workflows/ci.yml` running on `push`, `pull_request`, and `workflow_dispatch` (Ubuntu + Python 3.12 + Node 22: `ruff`, `mypy`, `pytest`, OpenAPI drift check, `web` typecheck/test/build, and hygiene suite).
  5. Implement `tests/hygiene/test_repo_hygiene.py` checking:
     - OpenAPI schema matches `web/src/api/schema.d.ts`;
     - `human/showcase.html` exists, has valid structure, and contains **zero** external `http://` or `https://` asset/link references;
     - All relative Markdown links in `README.md`, `docs/*.md`, and `human/*.md` resolve to existing files;
     - Zero legacy identifiers (`PlanFerry`, `/v1/`, `R01`, `T01`, `S0`, `0.5 Alpha`, `policy-v1`, `policy-v2`) remain in `forgecruise/`, `web/src/`, `README.md`, `docs/`, or `human/`;
     - Zero workstation paths (`/home/`) or secret patterns exist in tracked files.
- **Acceptance Criteria**:
  - All unit, integration, adapter, hygiene, and frontend tests pass 100%.
  - `.github/workflows/ci.yml` YAML is valid and mirrors the exact local verification commands.
- **Commit & Push**: `docs: add english docs, chinese human guide, offline showcase, and ci`

### Stage 6 — Full Pipeline Verification & `draft/` Cleanup

- **Implementation Tasks**:
  1. Execute a full end-to-end verification pass across the entire repository:
     - `ruff check .` & `ruff format --check .`
     - `mypy forgecruise`
     - `(cd web && npm run generate && npm test && npm run build)`
     - `pytest -q`
     - Smoke-test CLI commands (`forgecruise doctor --json`, `forgecruise spec list --json`, `forgecruise harness report --json`) and `forgecruise serve --demo-workspace` HTTP responses (`/`, `/api/overview`, `/api/specs`, `/api/runs`, `/api/harness`).
  2. Remove the temporary `draft/` directory (`git rm -r draft`) and remove `web/dist` if untracked/gitignored build artifacts exist so `git status` is spotless.
  3. Re-run `pytest -q` and `ruff check .` to confirm nothing references `draft/`.
- **Acceptance Criteria**:
  - Working tree is 100% clean (`git status --short` empty), `draft/` no longer exists, all tests and linters pass, and remote branch is up to date.
- **Commit & Push**: `chore: remove initial redesign draft after full verification`
