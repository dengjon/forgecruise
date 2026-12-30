# Extending ForgeCruise

ForgeCruise defines narrow structural `Protocol` interfaces in `forgecruise/ports.py` (`AgentRunner`, `GitHostAdapter`, `WorkspaceSandbox`, `WorktreeObserver`, and `SpecStore`). Because the decomposed `forgecruise/engine/` core depends strictly on these protocols rather than concrete adapter classes, teams can integrate custom coding CLIs, self-hosted Git platforms, or custom sandboxes without touching state-machine logic.

## Core Protocols (`forgecruise/ports.py`)

### 1. `AgentRunner`

```python
class AgentRunner(Protocol):
    def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult: ...
    def run_review(self, request: ReviewRequest) -> ReviewResult: ...
```

- **Built-in implementations**:
  - `MockRunner` (`forgecruise/runners/mock.py`): Zero-token deterministic runner with programmable `MockScenario` scripts for offline testing and demos.
  - `CodexRunner` (`forgecruise/runners/codex.py`): Subprocess wrapper around `codex exec --json` using version-gated coding flags (`--approve-for-me` on Codex `0.178+`, or `--full-auto` on legacy `0.105–0.177`, with no automatic fallback across profiles) and `--sandbox read-only` (plus probed optional flags) for independent review, built on `forgecruise/detect.py` capability probing and the shared stdin protocol and unified `(model, effort)` mapper in `forgecruise/runners/_protocol.py`.
  - `AntigravityRunner` (`forgecruise/runners/antigravity.py`): Subprocess wrapper around `agy --output-format json` with `--sandbox --json-schema` for independent review, sharing `forgecruise/runners/_protocol.py`.
  - `OrcaAgentRunner` (`forgecruise/ade/orca.py`): Optional **Coding-only** ADE runner driving visible Orca chat/terminal sessions (`agent launch` / `agent send` / `agent wait` / `agent read`) with chat session continuity across Coding and Auto-Fix rounds, paired with a decoupled headless `review_runner` (`antigravity` or `codex`).
- **Custom runner contract**:
  - Modify files inside `request.worktree_path` during `run_coding` only. Do not run `git push` or mutate `spec.md`.
  - Preserve the **Epistemic Isolation Invariant**: `run_review` must operate read-only against `request.diff_text` and `request.worktree_path` and must never load or inject `specs/lessons/*.yaml`.

### 2. `GitHostAdapter`

```python
class GitHostAdapter(Protocol):
    def ensure_pull_request(
        self, *, spec: SpecContract, branch_name: str, target_branch: str, head_sha: str, body: str
    ) -> PullRequestInfo: ...
    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None: ...
    def post_comment(self, *, pr_number: int, body: str) -> None: ...
    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo: ...
    def merge_pull_request(
        self, *, pr_number: int, target_branch: str, commit_title: str
    ) -> str: ...
```

- **Built-in implementations**:
  - `LocalGitAdapter` (`forgecruise/hosts/local.py`): Offline branch PR simulation backed by SQLite WAL and conflict-checked Git two-tree squash merges (`git merge-tree --write-tree` + `git commit-tree`).
  - `GitHubCLIAdapter` (`forgecruise/hosts/github.py`): Thin typed JSON wrapper around official `gh pr` subcommands and optional GitHub App Bot token minting.
  - `GitLabAdapter` (`forgecruise/hosts/gitlab.py`) & `BitbucketAdapter` (`forgecruise/hosts/bitbucket.py`, delegating to `bitbucket_cloud.py` / `bitbucket_server.py`): REST adapters for GitLab and Bitbucket Cloud/Server sharing HTTP/auth/comment helpers in `forgecruise/hosts/_common.py`.
- **Custom host contract**: Normalize remote check statuses into `CheckStatus` (`pending | passed | failed`), mergeability into `PullRequestInfo.mergeable`, and human review approval into `PullRequestInfo.approved`.

### 3. `WorkspaceSandbox` & `WorktreeObserver`

`WorkspaceSandbox` encapsulates worktree lifecycle (`prepare_worktree`, `cleanup_worktree`), deterministic 4-layer path boundary, operation-aware test integrity, symlink/ignored-input sealing (`check_path_boundaries`, `build_boundary_approval_grant`, `verify_boundary_approval_grant`), hook-disabled commits (`commit_all`), and sanitized verification (`run_verify`). Optional ADE UI projection hooks live in a separate non-fatal `WorktreeObserver` protocol (`report_worktree_status`, `attach_worktree_reference`, `get_worktree_metadata`).

- **Built-in implementations**:
  - `GitWorktreeSandbox` (`forgecruise/workspace.py`): Hardened Git worktree sandbox enforcing `-c core.hooksPath=/dev/null`, decoupled `BoundaryPolicyConfig` evaluation, content-addressed `BoundaryApprovalGrant` verification, non-waivable integrity sealing (`BoundaryNonWaivableReason`), and `build_sanitized_env`.
  - `OrcaWorktreeSandbox` & `OrcaWorktreeObserver` (`forgecruise/ade/orca.py`): Subclass of `GitWorktreeSandbox` creating background Orca-tracked worktrees (propagating `boundary_policy`) plus a non-fatal `WorktreeObserver` projecting card status, `--unread` badges on `Needs You` gates, and GitHub/GitLab/Bitbucket PR/MR URLs via `orca reference add`.
- Custom sandboxes (such as rootless container or microVM wrappers) should reuse `evaluate_path_boundaries`, `detect_dot_typo_roots`, and `build_sanitized_env` from `forgecruise/workspace.py`.

### 4. `SpecStore`

`FilesystemSpecStore` (`forgecruise/specs.py`) reads and writes `specs/active/<ID>-<slug>/spec.md` and `specs/archive/<ID>-<slug>/spec.md` under lock protection. Alternative stores must maintain unique `<PREFIX>-<NNN>` identifiers, cycle-free `depends_on` validation, and Spec frontmatter immutability during active runs.

### 5. ADE-Agnostic Atomic CLI Integration

External ADEs (Orca, Cursor, Claude Code, Codex, or CI orchestrators) can also integrate without implementing a Python adapter by composing ForgeCruise's deterministic `--json` atomic CLI primitives (`spec claim`, `check paths`, `verify`, `review`, `pr handoff`, and zero-token `run precheck`).

## Synchronizing Frontend OpenAPI Types

Whenever you extend FastAPI read-only endpoints in `forgecruise/api/app.py` or response models in `forgecruise/models.py`, regenerate the TypeScript definitions:

```bash
(cd web && npm run generate && npm test && npm run build)
```

Remember that `/api/*` must remain 100% read-only (`GET` and SSE only); expose any new state-changing workflow action through `forgecruise/cli/main.py`.
