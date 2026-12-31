<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.svg" />
    <img alt="ForgeCruise — Self-hosted, GitHub-first autonomous software engineering engine" src="docs/assets/hero-light.svg" width="100%" />
  </picture>
</p>

<p align="center">
  <a href="#zero-config-solo-quickstart-l0"><strong>Solo Quickstart</strong></a> &nbsp;·&nbsp;
  <a href="#system-architecture"><strong>Architecture</strong></a> &nbsp;·&nbsp;
  <a href="#autonomous-execution-lifecycle"><strong>Lifecycle &amp; Gates</strong></a> &nbsp;·&nbsp;
  <a href="#read-only-engineering-console--offline-showcase"><strong>Web Console</strong></a> &nbsp;·&nbsp;
  <a href="docs/showcase.html"><strong>Offline Showcase</strong></a> &nbsp;·&nbsp;
  <a href="#quickstart"><strong>Full Quickstart (L1–L4)</strong></a> &nbsp;·&nbsp;
  <a href="docs/overview.md"><strong>Docs (EN)</strong></a> &nbsp;·&nbsp;
  <a href="docs/zh/README.md"><strong>Guide (ZH)</strong></a>
</p>

---

**ForgeCruise** is a self-hosted autonomous software engineering engine built on **Python 3.12** and a read-only **React 19 + TypeScript** console. Start with **Zero-Config Solo (`L0`)** in any existing local Git repository—zero `.forgecruise/` config files, zero repo pollution, isolated worktree execution, 0-Lessons independent review, frozen-commit verification, and fail-closed `ff-only` landing—and scale progressively to **Single-Repo Spec Workflows (`L1–L2`)** and **Multi-Repo Control Planes & Read-Only Team Consoles (`L3–L4`)** across **GitHub**, **GitLab**, and **Bitbucket (Cloud & Server)**.

## Zero-Config Solo Quickstart (L0)

Requirements: **Python 3.12+**, **Git 2.38+** (**Git 2.40+** for `rebase` merge/promotion strategy via `git merge-tree --merge-base`), and a real local coding runner (**Codex CLI `0.178+`** (`codex`) or **Antigravity CLI `1.6.x`** (`agy`) authenticated on your machine).

```bash
# Install ForgeCruise into an isolated virtual environment
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Run a verified, isolated task inside any existing Git repo (zero repo config required)
forgecruise do "Add input validation to the cursor parser and cover edge cases with a new unit test"
forgecruise tasks                 # Reconcile and inspect active solo tasks
forgecruise diff SOLO-001 --stat  # Inspect pinned base_sha..head_sha patch
forgecruise merge SOLO-001        # Fail-closed, zero-drift ff-only landing onto your local branch
forgecruise drop SOLO-001         # Or safely discard worktree, temp branch, and task cache
```

> **Honest Trust & Execution Boundaries**:
> - **Same-UID Boundary**: L0 Solo isolates Git worktrees, disables Git hooks (`-c core.hooksPath=/dev/null`), scrubs sensitive credentials (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GH_TOKEN`, etc.) and host toolchain overrides (`CARGO_HOME`, `GOPATH`, `RUSTUP_HOME`), and stores all state outside the repository (`~/.local/state/forgecruise/repos/<key>/`, overridable via `FORGECRUISE_SOLO_STATE_DIR`). Verification commands still execute under your local OS user UID—an explicit **Trust Gate** prompts on TTY (and fails closed in non-TTY/CI without `--trust-repo`) before running repo-sourced verify commands or auto-approving providers (`agy`).
> - **Real Runner vs. Mock**: `--agent mock` is strictly for offline dry-runs and CI; mock runs are marked `SIMULATED` and are rejected by `forgecruise merge`. Real convergence latency depends on your model, prompt scope, and test suite—see the [Real-Runner Smoke Benchmark Checklist](docs/workflow.md#real-runner-smoke-benchmark-protocol) rather than relying on synthetic timings.

### Progressive Layering (`L0` -> `L1–L4`)

| Layer | Scope | Entry Commands | State Location |
| --- | --- | --- | --- |
| **L0 — Zero-Config Solo** | One developer, any local Git repo, zero repo files | `forgecruise do`, `tasks`, `diff`, `merge`, `drop` | Out-of-repo (`~/.local/state/forgecruise/repos/<key>/`) |
| **L1–L2 — Single-Repo Spec & Quality** | Versioned `Spec` contracts, 5 `Needs You` gates (including opt-in research synthesis), lessons, PRs | `forgecruise init`, `spec new/ready`, `run once/daemon`, `pr approve` | `.forgecruise/config.yaml` + `specs/` + SQLite WAL |
| **L3–L4 — Multi-Repo Control Plane & Team Console** | External `engineering-specs` workspace, split-stage `fc/state` handoff, read-only SSE console | `forgecruise workspace init`, `project add`, `run daemon --all-projects`, `serve` | Dedicated control-plane repo + per-project SQLite WAL |

## First-Principles Invariants

| Invariant | How ForgeCruise Enforces It |
| --- | --- |
| **1 Spec = 1 Worktree = 1 PR** | Every task maps `1:1` to an isolated `git worktree` and Pull Request. Multi-step changes compose cleanly via `target_branch` and `depends_on` without heavyweight task trees. |
| **5 High-Leverage Human Gates** | Routine feature-branch work flows zero-touch; engineers are interrupted only at five crisp `Needs You` gates (`spec_review_required`, `path_boundary_violation`, `circuit_breaker_tripped`, `awaiting_pr_approval`, and opt-in L1–L4 `research_decision_required` — never triggered in L0 Solo or legacy SPIKEs). |
| **Deterministic Control-Plane Truth & Semantic Boundaries** | Python directly inspects `git diff` across a decoupled 4-layer boundary model (hard `protected_paths`, `verification_control_paths`, operation-aware `test_integrity_mode`, `allowed_paths_mode`, and advisory `diff_stats` budgets), disables Git hooks (`-c core.hooksPath=/dev/null`), scrubs host credentials from subprocess environments, supports content-addressed owner-host-only `forgecruise run approve-boundary` resume without mutating `spec.md`, and checks real `verify_cmd` exit codes. |
| **Single Mutation Surface** | All state mutations flow strictly through Git files, `forgecruise` CLI commands, and native Pull Requests. FastAPI exposes read-only `GET /api/*` and `/api/events` SSE exclusively. |
| **Epistemic Reviewer Isolation & Convergent Review** | Git-tracked engineering lessons (`specs/lessons/*.yaml`) inject into Coding and Auto-Fix runs only—never into `AgentRunner.run_review(request)` by signature construction. Unified discovery review (`scope_policy: frozen_delta` on Auto-Fix rounds, optional independent `SKEPTIC_VERIFY` false-positive adjudication, and blind multi-seat Council review on protected/Promotion branches) eliminates false-positive review churn while keeping review strictly read-only. |

---

## System Architecture

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.svg" />
    <img alt="ForgeCruise System Architecture" src="docs/assets/architecture-light.svg" width="100%" />
  </picture>
</p>

> Want to explore the architecture interactively without starting a server? Open the self-contained, zero-dependency static board at **[`docs/showcase.html`](docs/showcase.html)** directly in any browser (clickable topology, animated state machine, 4-gate pipeline simulator, and epistemic isolation lab).

---

## Autonomous Execution Lifecycle

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/lifecycle-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/lifecycle-light.svg" />
    <img alt="ForgeCruise Autonomous Execution Lifecycle" src="docs/assets/lifecycle-light.svg" width="100%" />
  </picture>
</p>

---

## Read-Only Engineering Console & Offline Showcase

ForgeCruise ships with a precision **3-view read-only Web Engineering Console** (`Specs`, `Runs`, `Harness`) powered by live Server-Sent Events (`/api/events`) and Light/Dark themes—complete with `Needs You` CLI copy callouts, segmented stage latency splits, vertical multi-round execution timelines, and epistemic isolation badges.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/console-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/console-light.png" />
    <img alt="ForgeCruise 3-View Read-Only Engineering Console" src="docs/assets/console-light.png" width="100%" />
  </picture>
</p>

| Surface | Mode | What You Get |
| --- | --- | --- |
| **Live Engineering Console** (`forgecruise serve` or `--demo-workspace`) | Live SSE + SQLite WAL | Real-time `Specs` (5 flow lanes, `Needs You` banner with `boundary_pause` offending paths, host ownership, non-waivable reason pills, and remote Dispatch callouts, integration branch filter & Promotion progress), `Runs` (vertical timeline, latency split, Boundary & Integrity Telemetry distinguishing detected vs 0-Lesson audited signals and active vs historical grants, stage & optional ADE badges, diff viewer), and `Harness` (KPI meters, `allowed_paths_mode`/`test_integrity_mode` policy badges, recurring failure clusters with local structured incident evidence, delivery recovery counts separating later merge from underlying defect resolution, measured step effort, direct failing-attempt drill-down into `Runs`, `test_integrity`/`scope_drift` clusters, advisory suggestions, and lessons catalog) with **Project (`All Projects` / single)** and **Owner (`All` / `Mine` / member)** switching. |
| **Static Interactive Showcase** ([`docs/showcase.html`](docs/showcase.html)) | 100% Air-Gapped HTML | Single-file, zero-external-URL architecture showcase featuring an interactive system panorama, SVG state machine sandbox, 4-layer cross-section map, 4-gate pipeline simulator, and live lesson routing lab. |

---

## Quickstart

**L1–L4 (Web Console, Single-Repo Specs & Multi-Repo Control Plane)** — Requirements: **Python 3.12+**, **Git 2.38+** (**Git 2.40+** for `rebase` merge/promotion strategy via `git merge-tree --merge-base`), and **Node.js 22+** (for building the Web Console). Optional: GitHub CLI (`gh`) and Codex CLI (`codex` 0.178+) or Antigravity CLI (`agy` 1.6.x) for live GitHub and LLM execution.

```bash
# 1. Install ForgeCruise in an isolated virtual environment
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# 2. Build the read-only 3-view Web Engineering Console
(cd web && npm ci && npm run generate && npm run build)

# 3. Launch an isolated, pre-populated demo workspace immediately
forgecruise serve --demo-workspace
```

Open `http://127.0.0.1:8787` to inspect **Specs**, **Runs**, and **Harness** live with automatic SSE updates and Light/Dark themes.

### Run Inside Your Own Repository (L1–L2 Single-Repo Spec Workflow)

```bash
forgecruise init
forgecruise doctor
forgecruise spec new fix tighten-timeout-handling --allowed-path app/
forgecruise spec ready FIX-001
forgecruise run once --spec FIX-001
forgecruise pr approve FIX-001
forgecruise harness diagnose
```

### Run From a Dedicated Multi-Repo Control Plane (L3–L4 Out-of-Repo Mode)

To keep target repositories 100% free of operational specs and deployment configs, initialize a dedicated control-plane repository (for example, `engineering-specs`). `forgecruise workspace init` scaffolds `.forgecruise/workspace.yaml`, `.gitignore` rules (`.forgecruise/state/`, `.forgecruise/local.yaml`, `*.pem`), and starter `README.md` / `AGENTS.md` (opt out with `--no-docs`):

```bash
# 1. Initialize the control-plane workspace (optionally persisting github_app metadata)
forgecruise workspace init --runner antigravity --host github \
  --app-id 123456 --installation-id 789012

# 2. Or configure github_app + install the chmod 600 private key in one step
forgecruise bot setup --app-id 123456 --installation-id 789012 --key-file /path/to/app.pem

# 3. Register target repositories and run single-project or multi-project loops
forgecruise project add my-service --repo-url https://github.com/org/my-service.git --sync
forgecruise spec new fix tighten-timeout-handling -p my-service --allowed-path app/
forgecruise spec ready FIX-001 -p my-service
forgecruise run once -p my-service --spec FIX-001

# 4. Run one shared-host daemon + read-only Team Console across all projects
forgecruise run daemon --all-projects
forgecruise serve --host 0.0.0.0 --port 8787
```

### Collaboration Modes: Solo, Shared-Host & Hybrid Split-Stage

ForgeCruise scales seamlessly across three deployment topologies without changing Spec authoring:

| Mode | Topology | Typical Commands |
| --- | --- | --- |
| **Solo** | Single developer machine running `worker_role: all` (single-repo or local control-plane). | `forgecruise run once` / `forgecruise run daemon` |
| **Shared-Host** | Central team server coordinating multiple GitHub / GitLab / Bitbucket repos from one `engineering-specs` workspace behind a reverse proxy / SSO. | `forgecruise run daemon --all-projects` + `forgecruise serve` |
| **Hybrid Split-Stage** | Engineer laptops run fast **Local Dispatch** (`--role dispatch --owner me`), push branches & publish platform-agnostic `fc/state` handoff envelopes; the shared server runs **Shared Converge** (`--role converge --all-projects`) for independent review, full CI verification, and merge. | Laptop: `forgecruise run daemon --all-projects --role dispatch --owner me`<br>Server: `forgecruise run daemon --all-projects --role converge` |

### Optional Orca ADE Integration & Atomic CLI Primitives

ForgeCruise remains 100% standalone with zero hard dependency on any IDE/ADE, and supports two complementary integration paths for Agentic Development Environments (such as **Orca**, Cursor, Claude Code, or Codex):

- **Hybrid ADE Backend (Approach A)**: Set `sandbox: orca`, `runner: orca`, and a decoupled headless `review_runner: antigravity` (or `codex`) in `.forgecruise/local.yaml` so Dispatch worktrees and Coding/Auto-Fix chat sessions appear natively in Orca (projected via `OrcaWorktreeObserver` with live card status, cross-platform PR/MR links, and `--unread` attention badges on `Needs You` gates) while Independent Review stays OS-sandboxed in headless mode with zero lessons injected.
- **ADE-Agnostic Atomic CLI Primitives & Zero-Token Automations (Approach B)**: Interactive ADE sessions can invoke deterministic `--json` governance primitives directly (`forgecruise spec claim`, `forgecruise check paths`, `forgecruise verify`, `forgecruise review`, `forgecruise pr handoff`), and Orca Automations can gate runs with zero LLM tokens using `forgecruise run precheck --role dispatch --owner me --all-projects` (exits `0` when actionable work exists, `1` when idle).

Multi-Spec initiatives targeting a shared integration branch compose via `base_branch`, `forgecruise spec retarget`, and `forgecruise spec promote <branch> --into main` (creating a Promotion Spec with configurable `merge_strategy` and holistic integration review). See [Unified Spec Workflow](docs/workflow.md) and [CLI & Config](docs/cli-and-config.md) for full references.

Canonical Spec control-plane layout:

```text
engineering-specs/
├── .gitignore                        # Ignores .forgecruise/state/, .forgecruise/local.yaml, *.pem
├── README.md                         # Generated starter operator guide (never overwritten)
├── AGENTS.md                         # Generated control-plane agent guardrails (never overwritten)
├── .forgecruise/
│   ├── workspace.yaml                # Shared defaults (runner, host, github_app, branch/path guards)
│   ├── local.yaml                    # Gitignored per-machine overrides
│   └── state/                        # Gitignored managed clones, worktrees, SQLite WAL DB
└── projects/
    └── my-service/
        ├── config.yaml               # Target repo_url/repo_path, default_branch, verify/setup cmds
        └── specs/
            ├── active/               # Active Spec contracts (<ID>-<slug>/spec.md)
            ├── archive/              # Merged/archived Spec contracts
            └── lessons/              # Git-persisted engineering lessons
```

Minimal `.forgecruise/workspace.yaml` and `projects/my-service/config.yaml`:

```yaml
# .forgecruise/workspace.yaml
projects_dir: projects
min_engine_version: "1.1.0"
runner: antigravity
host: github
github_app:
  app_id: 123456
  installation_id: 789012
  private_key_path: ~/.config/forgecruise/bot.pem
  bot_name: forgecruise-bot[bot]
```

```yaml
# projects/my-service/config.yaml
project_name: my-service
repo_url: https://github.com/org/my-service.git
default_branch: main
default_verify_cmd: "pytest -q"
```

Optionally export `FORGECRUISE_WORKSPACE=/path/to/engineering-specs` so running `forgecruise` inside any pure target clone auto-matches its project by `git remote origin`. See [CLI & Config](docs/cli-and-config.md) for full flag references.

---

## Harness Evolution & Epistemic Reviewer Isolation

ForgeCruise continuously aggregates run telemetry (`first_pass_review_rate`, `avg_autofix_rounds`, `human_intervention_rate`, and `P50`/`P95` stage latencies), clusters recurring local structured step outcomes and gate failures with delivery recovery visibility (`affected_deliveries` vs. `merged_deliveries`—explicitly separating later delivery merge from underlying defect resolution), honest measured step effort (`measured_ms` across `measured_count` measured steps), and bounded redacted `latest_evidence` for direct failing-attempt drill-down into `Runs`, and surfaces deterministic read-only **Improvement Suggestions** across both `forgecruise harness diagnose --json` and `GET /api/harness`.

When an Auto-Fix round reveals a reusable engineering rule, distill and curate it as a Git-versioned YAML record under `specs/lessons/<LES-ID>.yaml`:

```bash
forgecruise lesson distill --run run-001
forgecruise lesson activate LES-001
```

By interface signature, `AgentRunner.run_coding(request, lessons)` receives matching `active` lessons while `AgentRunner.run_review(request)` accepts zero lesson inputs—preventing shared prompt priors from blinding independent code review.

---

## Documentation

| Track | Path | Coverage |
| --- | --- | --- |
| **Offline Visual Showcase** | [docs/showcase.html](docs/showcase.html) | Air-gapped interactive architecture panorama, state machine sandbox, 4-gate simulator & Harness lab |
| **English Technical Reference** | [Overview](docs/overview.md) · [Workflow](docs/workflow.md) · [Architecture](docs/architecture.md) · [Harness](docs/harness.md) · [CLI & Config](docs/cli-and-config.md) · [Extending](docs/extending.md) | First principles, Spec contract schema, sandbox guarantees, diagnostics, CLI flags & custom adapters |
| **Chinese Engineer Playbook** | [Guide Index](docs/zh/README.md) · [Workflow Guide](docs/zh/workflow-guide.md) · [Codebase Map](docs/zh/codebase-map.md) · [Harness Deep Dive](docs/zh/harness-evolution.md) | First-principles trade-offs, daily spec authoring playbook, module index & epistemic isolation guide |

## Contributing & License

See [AGENTS.md](AGENTS.md) for contributor invariants and local verification commands. Released under the [MIT License](LICENSE).
