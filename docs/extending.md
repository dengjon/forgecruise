# Extending ForgeCruise

ForgeCruise defines four narrow structural `Protocol` interfaces in `forgecruise/ports.py`. Because `WorkflowEngine` depends strictly on these protocols rather than concrete adapter classes, teams can integrate custom coding CLIs, self-hosted Git platforms, or custom sandboxes without touching state-machine logic.

## Core Protocols (`forgecruise/ports.py`)

### 1. `AgentRunner`

```python
class AgentRunner(Protocol):
    def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult: ...
    def run_review(self, request: ReviewRequest) -> ReviewResult: ...
```

- **Built-in implementations**:
  - `MockRunner` (`forgecruise/runners/mock.py`): Zero-token deterministic runner with programmable `MockScenario` scripts for offline testing and demos.
  - `CodexRunner` (`forgecruise/runners/codex.py`): Subprocess wrapper around `codex exec --json --full-auto` (for coding/autofix) and `codex exec --json --sandbox read-only` (for independent review).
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
  - `GitHubCLIAdapter` (`forgecruise/hosts/github.py`): Thin typed JSON wrapper around official `gh pr` subcommands.
- **Custom host contract**: Normalize remote check statuses into `CheckStatus` (`pending | passed | failed`), mergeability into `PullRequestInfo.mergeable`, and human review approval into `PullRequestInfo.approved`.

### 3. `WorkspaceSandbox`

`WorkspaceSandbox` encapsulates worktree lifecycle (`prepare_worktree`, `cleanup_worktree`), deterministic path boundary checks (`check_path_boundaries`), hook-disabled commits (`commit_all`), and sanitized verification (`run_verify`). Custom sandboxes (such as rootless container or microVM wrappers) should reuse `evaluate_path_boundaries` and `build_sanitized_env` from `forgecruise/workspace.py`.

### 4. `SpecStore`

`FilesystemSpecStore` (`forgecruise/specs.py`) reads and writes `specs/active/<ID>-<slug>/spec.md` and `specs/archive/<ID>-<slug>/spec.md`. Alternative stores must maintain unique `<PREFIX>-<NNN>` identifiers, cycle-free `depends_on` validation, and Spec frontmatter immutability during active runs.

## Synchronizing Frontend OpenAPI Types

Whenever you extend FastAPI read-only endpoints in `forgecruise/api/app.py` or response models in `forgecruise/models.py`, regenerate the TypeScript definitions:

```bash
(cd web && npm run generate && npm test && npm run build)
```

Remember that `/api/*` must remain 100% read-only (`GET` and SSE only); expose any new state-changing workflow action through `forgecruise/cli/main.py`.
