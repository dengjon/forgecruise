# Overview & First Principles

ForgeCruise is a self-hosted, GitHub-first autonomous software engineering engine designed around a clear division of responsibility: **engineers define intent, architectural boundaries, and merge sign-off; autonomous agents handle isolated coding, independent review, bounded repair, and deterministic verification.**

## Core Mental Model

1. **One Unified Spec Contract (`1 Spec = 1 Isolated Git Worktree = 1 Pull Request`)**
   Every unit of engineering work—whether a new capability (`feat`), defect repair (`fix`), structural cleanup (`refactor`), or optimization (`perf`)—is expressed in one unified Markdown + YAML file at `specs/active/<ID>-<slug>/spec.md`. Multi-step initiatives compose naturally through Git branches (`target_branch`) and explicit upstream edges (`depends_on`).
2. **Minimal, High-Leverage Human-in-the-Loop (`Needs You`)**
   Routine changes on feature branches run end-to-end without manual babysitting. ForgeCruise pauses for an engineer only at four high-leverage decision points:
   - `spec_review_required`: Upfront contract sign-off before spending tokens on high-impact changes.
   - `path_boundary_violation`: Worktree diff touched unauthorized `protected_paths` or escaped `allowed_paths`.
   - `circuit_breaker_tripped`: Review findings or verification failures remained unresolved after `max_autofix_rounds` (default `2`), or a real Git merge conflict occurred.
   - `awaiting_pr_approval`: All verification checks and independent review passed on a protected branch (`main`, `master`, `release/*`), awaiting final human Pull Request approval.
3. **Single Mutation Surface & Read-Only Precision Web Console**
   Every state mutation happens through Git files, `forgecruise` CLI commands, or native GitHub Pull Requests. The FastAPI HTTP layer (`/api/*`) exposes `GET` and Server-Sent Events (`/api/events`) endpoints exclusively, eliminating dual-write drift, authentication form complexity, and stale browser state conflicts.
4. **Harness Advisor & Epistemically Isolated Lessons**
   ForgeCruise captures structured stage timings and failure clusters, generates read-only advisory suggestions, and curates Git-tracked lessons (`specs/lessons/*.yaml`) injected exclusively into Coding and Auto-Fix prompts—never into Independent Code Review.

## Deliberate System Boundaries

ForgeCruise intentionally omits heavyweight distributed machinery that adds operational friction without improving code quality:

- **Flat Python package (`forgecruise/`)**: Direct `1:1` mapping between repository paths and `import forgecruise.*`.
- **Single-writer local orchestrator**: SQLite in WAL mode with deterministic startup recovery of interrupted runs instead of distributed lease fencing.
- **In-place isolated worktree verification**: Path guards and `verify_cmd` run directly inside the task's isolated `git worktree` with hooks disabled and sensitive environment variables scrubbed, rather than replaying patch files into a second worktree.
- **Official CLI integration**: Thin typed adapters over `gh pr` and `codex exec --json` alongside zero-token offline `LocalGitAdapter` and `MockRunner` implementations.

Continue to [Unified Spec Workflow & Human Gates](workflow.md) for the complete contract lifecycle.
