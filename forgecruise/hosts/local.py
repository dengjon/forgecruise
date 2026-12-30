"""Offline `LocalPrStore` and `LocalGitAdapter` simulating branch PRs, checks, and merges."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from forgecruise.hosts._common import (
    DEFAULT_GIT_TIMEOUT_SEC,
    GitHostError,
    approval_time_floor,
    check_branch_arg,
    check_refresh_target,
    normalize_ignored_pending_contexts,
)
from forgecruise.models import (
    CheckStatus,
    MergeStrategy,
    PullRequestInfo,
    PullRequestState,
    SpecContract,
    utc_now_iso,
)
from forgecruise.store import RuntimeStore, enable_sqlite_wal_mode
from forgecruise.workspace import (
    GitRepoLocks,
    build_sanitized_env,
    classify_merge_tree_write_result,
)

LOCAL_HOST_DB_FILENAME = "local_host.db"
LOCAL_PR_SCHEMA_VERSION = 1

_LOCAL_FAILED_STATES = frozenset(
    {"failure", "failed", "fail", "error", "stopped", "canceled", "cancelled"}
)
_LOCAL_PENDING_STATES = frozenset({"pending", "running", "inprogress"})
_LOCAL_PASSED_STATES = frozenset({"success", "successful", "passed", "pass"})


def rollup_local_checks(
    pr: PullRequestInfo,
    commit_statuses: Sequence[Mapping[str, Any]] | None,
    *,
    ignored_pending_status_contexts: Iterable[str] = (),
) -> tuple[CheckStatus, str]:
    """Merge `local_prs.checks_status` with `local_commit_statuses` fail-closed."""
    ignored_contexts = normalize_ignored_pending_contexts(ignored_pending_status_contexts)
    failed_names: list[str] = []
    pending_names: list[str] = []
    passed_count = 0

    for entry in commit_statuses or ():
        if not isinstance(entry, Mapping):
            continue
        state = str(entry.get("state") or "").strip().lower()
        if not state:
            continue
        raw_ctx = entry.get("context")
        exact_ctx = raw_ctx if isinstance(raw_ctx, str) else ""
        if state in _LOCAL_PENDING_STATES and exact_ctx and exact_ctx in ignored_contexts:
            continue
        name = exact_ctx or "status"
        if state in _LOCAL_FAILED_STATES:
            failed_names.append(name)
        elif state not in _LOCAL_PASSED_STATES:
            # Fail-closed: external pending and unknown states block merge as PENDING
            pending_names.append(name)
        else:
            passed_count += 1

    pr_summary = pr.checks_summary.strip()
    if pr.checks_status == CheckStatus.FAILED or failed_names:
        parts: list[str] = []
        if pr.checks_status == CheckStatus.FAILED and pr_summary:
            parts.append(pr_summary)
        if failed_names:
            parts.append(f"Failed commit statuses: {', '.join(failed_names)}")
        return CheckStatus.FAILED, "; ".join(parts) if parts else "Local checks failed"

    if pr.checks_status == CheckStatus.PENDING or pending_names:
        parts = []
        if pr.checks_status == CheckStatus.PENDING and pr_summary:
            parts.append(pr_summary)
        if pending_names:
            parts.append(f"Pending commit statuses: {', '.join(pending_names)}")
        return CheckStatus.PENDING, "; ".join(parts) if parts else "Local checks pending"

    if passed_count > 0 and (not pr_summary or pr_summary == "Local checks clean"):
        return CheckStatus.PASSED, f"{passed_count} check(s) green"
    return CheckStatus.PASSED, pr.checks_summary


class LocalGitError(GitHostError):
    """Raised when local Git PR operations, state guards, or merges fail."""


class LocalPrStore:
    """Isolated transactional SQLite WAL store for offline simulated PRs and commit statuses."""

    def __init__(self, db_path: Path, *, read_only: bool = False) -> None:
        self.db_path = db_path
        if not read_only:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        existing = read_only and self.db_path.is_file()
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._conn = sqlite3.connect(
            self.db_path.resolve().as_uri() + "?mode=ro"
            if existing
            else (":memory:" if read_only else str(self.db_path)),
            uri=existing,
            check_same_thread=False,
            isolation_level=None,
        )
        try:
            self._conn.row_factory = sqlite3.Row
            if not read_only:
                self._configure_connection()
            if not existing:
                self._migrate_schema()
            if read_only:
                self._conn.execute("PRAGMA query_only=ON")
        except BaseException:
            self._conn.close()
            raise

    @classmethod
    def for_runtime_store(cls, store: RuntimeStore) -> LocalPrStore:
        """Open the sibling `<db_dir>/local_host.db` store alongside a `RuntimeStore`."""
        return cls(store.db_path.parent / LOCAL_HOST_DB_FILENAME, read_only=store.read_only)

    def _configure_connection(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=5000;")
            enable_sqlite_wal_mode(self._conn)
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")

    @contextmanager
    def _write_tx(self) -> Iterator[None]:
        with self._lock:
            is_outer = self._tx_depth == 0
            if is_outer:
                self._conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield
                if is_outer and self._conn.in_transaction:
                    self._conn.execute("COMMIT")
            except BaseException:
                self._tx_depth -= 1
                if is_outer and self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                self._tx_depth -= 1

    def _migrate_schema(self) -> None:
        with self._lock:
            row = self._conn.execute("PRAGMA user_version;").fetchone()
            if row and int(row[0]) >= LOCAL_PR_SCHEMA_VERSION:
                return

        with self._write_tx():
            row = self._conn.execute("PRAGMA user_version;").fetchone()
            if row and int(row[0]) >= LOCAL_PR_SCHEMA_VERSION:
                return
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS local_prs (
                    number INTEGER PRIMARY KEY AUTOINCREMENT,
                    spec_id TEXT NOT NULL,
                    branch_name TEXT NOT NULL UNIQUE,
                    target_branch TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    head_sha TEXT NOT NULL,
                    state TEXT NOT NULL,
                    approved INTEGER NOT NULL DEFAULT 0,
                    approver TEXT,
                    checks_status TEXT NOT NULL DEFAULT 'passed',
                    checks_summary TEXT NOT NULL DEFAULT '',
                    merge_sha TEXT,
                    comments_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS local_commit_statuses (
                    sha TEXT NOT NULL,
                    context TEXT NOT NULL,
                    state TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    target_url TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (sha, context)
                )
                """
            )
            self._conn.execute(f"PRAGMA user_version = {LOCAL_PR_SCHEMA_VERSION};")

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> LocalPrStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @staticmethod
    def _row_to_pr(row: sqlite3.Row) -> PullRequestInfo:
        number = int(row["number"])
        state = PullRequestState(row["state"])
        raw_merge_sha = row["merge_sha"]
        merge_sha = (
            raw_merge_sha.strip()
            if state == PullRequestState.MERGED
            and isinstance(raw_merge_sha, str)
            and raw_merge_sha.strip()
            else None
        )
        return PullRequestInfo(
            number=number,
            url=f"local://pr/{number}",
            branch_name=row["branch_name"],
            target_branch=row["target_branch"],
            head_sha=row["head_sha"],
            merge_sha=merge_sha,
            state=state,
            approved=bool(row["approved"]),
            approval_time_floor=approval_time_floor(row["created_at"]),
            checks_status=CheckStatus(row["checks_status"]),
            checks_summary=row["checks_summary"],
            mergeable=True,
        )

    def upsert_local_pr(
        self,
        *,
        spec_id: str,
        branch_name: str,
        target_branch: str,
        title: str,
        body: str,
        head_sha: str,
        refresh_number: int | None = None,
    ) -> PullRequestInfo:
        """Create or update an offline simulated Pull Request record under `BEGIN IMMEDIATE`."""
        now = datetime.now(UTC).isoformat()
        with self._write_tx():
            existing = self._conn.execute(
                "SELECT * FROM local_prs WHERE branch_name = ?",
                (branch_name,),
            ).fetchone()
            if refresh_number is not None:
                check_refresh_target(
                    self._row_to_pr(existing) if existing is not None else None,
                    refresh_number,
                    branch_name,
                    target_branch,
                    head_sha,
                )
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO local_prs (
                        spec_id, branch_name, target_branch, title, body,
                        head_sha, state, approved, checks_status, checks_summary,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'passed', 'Local checks clean', ?, ?)
                    """,
                    (
                        spec_id,
                        branch_name,
                        target_branch,
                        title,
                        body,
                        head_sha,
                        PullRequestState.OPEN.value,
                        now,
                        now,
                    ),
                )
            else:
                reopening_for_new_cycle = (
                    existing["state"] != PullRequestState.OPEN.value
                    or existing["spec_id"] != spec_id
                )
                if reopening_for_new_cycle:
                    self._conn.execute(
                        """
                        UPDATE local_prs SET
                            spec_id=?,
                            target_branch=?,
                            title=?,
                            body=?,
                            head_sha=?,
                            state=?,
                            approved=0,
                            approver=NULL,
                            checks_status='passed',
                            checks_summary='Local checks clean',
                            merge_sha=NULL,
                            comments_json='[]',
                            updated_at=?
                        WHERE branch_name=?
                        """,
                        (
                            spec_id,
                            target_branch,
                            title,
                            body,
                            head_sha,
                            PullRequestState.OPEN.value,
                            now,
                            branch_name,
                        ),
                    )
                else:
                    # Reset approval if a new commit was pushed to the PR branch
                    keep_approved = (
                        int(existing["approved"]) if existing["head_sha"] == head_sha else 0
                    )
                    self._conn.execute(
                        """
                        UPDATE local_prs SET
                            target_branch=?,
                            title=?,
                            body=?,
                            head_sha=?,
                            state=?,
                            approved=?,
                            updated_at=?
                        WHERE branch_name=?
                        """,
                        (
                            target_branch,
                            title,
                            body,
                            head_sha,
                            PullRequestState.OPEN.value,
                            keep_approved,
                            now,
                            branch_name,
                        ),
                    )
            row = self._conn.execute(
                "SELECT * FROM local_prs WHERE branch_name = ?",
                (branch_name,),
            ).fetchone()
        assert row is not None
        return self._row_to_pr(row)

    def get_local_pr(
        self, *, branch_name: str | None = None, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Fetch an offline Pull Request by `pr_number` or `branch_name`."""
        with self._lock:
            if pr_number is not None:
                row = self._conn.execute(
                    "SELECT * FROM local_prs WHERE number = ?", (pr_number,)
                ).fetchone()
            elif branch_name is not None:
                row = self._conn.execute(
                    "SELECT * FROM local_prs WHERE branch_name = ?", (branch_name,)
                ).fetchone()
            else:
                row = None
        return self._row_to_pr(row) if row else None

    def get_local_pr_body(self, *, pr_number: int) -> str | None:
        """Fetch the markdown body of an offline Pull Request, or None if not found."""
        with self._lock:
            row = self._conn.execute(
                "SELECT body FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
        return str(row["body"]) if row is not None else None

    def append_local_pr_comment(self, *, pr_number: int, body: str) -> None:
        """Record a comment on an open offline Pull Request under `BEGIN IMMEDIATE`."""
        now = utc_now_iso()
        with self._write_tx():
            row = self._conn.execute(
                "SELECT state, comments_json FROM local_prs WHERE number = ?",
                (pr_number,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Local PR #{pr_number} not found")
            if row["state"] != PullRequestState.OPEN.value:
                raise LocalGitError(
                    f"Cannot comment on {row['state']} local Pull Request #{pr_number}"
                )
            comments: list[dict[str, str]] = json.loads(row["comments_json"])
            comments.append({"body": body, "created_at": now})
            self._conn.execute(
                "UPDATE local_prs SET comments_json=?, updated_at=? WHERE number=?",
                (json.dumps(comments), now, pr_number),
            )

    def list_local_pr_comments(self, *, pr_number: int) -> list[dict[str, str]]:
        """List comments recorded on an offline Pull Request."""
        with self._lock:
            row = self._conn.execute(
                "SELECT comments_json FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
        if row is None:
            return []
        result: list[dict[str, str]] = json.loads(row["comments_json"])
        return result

    def set_local_pr_approved(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Mark an open offline Pull Request as approved under `BEGIN IMMEDIATE`."""
        now = utc_now_iso()
        with self._write_tx():
            existing = self._conn.execute(
                "SELECT state FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
            if existing is None:
                raise KeyError(f"Local PR #{pr_number} not found")
            if existing["state"] != PullRequestState.OPEN.value:
                raise LocalGitError(
                    f"Cannot approve {existing['state']} local Pull Request #{pr_number}"
                )
            self._conn.execute(
                "UPDATE local_prs SET approved=1, approver=?, updated_at=? WHERE number=?",
                (approver, now, pr_number),
            )
            row = self._conn.execute(
                "SELECT * FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
        assert row is not None
        return self._row_to_pr(row)

    def set_local_pr_merged(self, *, pr_number: int, merge_sha: str) -> PullRequestInfo:
        """Mark an open offline Pull Request as merged under `BEGIN IMMEDIATE`."""
        now = utc_now_iso()
        with self._write_tx():
            existing = self._conn.execute(
                "SELECT state FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
            if existing is None:
                raise KeyError(f"Local PR #{pr_number} not found")
            if existing["state"] != PullRequestState.OPEN.value:
                raise LocalGitError(
                    f"Cannot merge {existing['state']} local Pull Request #{pr_number}"
                )
            self._conn.execute(
                """
                UPDATE local_prs
                SET state=?, merge_sha=?, updated_at=?
                WHERE number=?
                """,
                (PullRequestState.MERGED.value, merge_sha, now, pr_number),
            )
            row = self._conn.execute(
                "SELECT * FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
        assert row is not None
        return self._row_to_pr(row)

    def set_local_pr_closed(self, *, pr_number: int) -> PullRequestInfo:
        """Mark an open offline Pull Request as closed under `BEGIN IMMEDIATE`."""
        now = utc_now_iso()
        with self._write_tx():
            existing = self._conn.execute(
                "SELECT state FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
            if existing is None:
                raise KeyError(f"Local PR #{pr_number} not found")
            if existing["state"] != PullRequestState.OPEN.value:
                raise LocalGitError(
                    f"Cannot close {existing['state']} local Pull Request #{pr_number}"
                )
            self._conn.execute(
                "UPDATE local_prs SET state=?, updated_at=? WHERE number=?",
                (PullRequestState.CLOSED.value, now, pr_number),
            )
            row = self._conn.execute(
                "SELECT * FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
        assert row is not None
        return self._row_to_pr(row)

    def set_local_pr_checks(
        self,
        *,
        pr_number: int,
        status: CheckStatus,
        summary: str = "",
    ) -> PullRequestInfo:
        """Update check status on an open offline Pull Request under `BEGIN IMMEDIATE`."""
        now = utc_now_iso()
        with self._write_tx():
            existing = self._conn.execute(
                "SELECT state FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
            if existing is None:
                raise KeyError(f"Local PR #{pr_number} not found")
            if existing["state"] != PullRequestState.OPEN.value:
                raise LocalGitError(
                    f"Cannot update checks on {existing['state']} local Pull Request #{pr_number}"
                )
            self._conn.execute(
                """
                UPDATE local_prs
                SET checks_status=?, checks_summary=?, updated_at=?
                WHERE number=?
                """,
                (status.value, summary, now, pr_number),
            )
            row = self._conn.execute(
                "SELECT * FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
        assert row is not None
        return self._row_to_pr(row)

    def list_open_local_prs(self, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        """List open offline Pull Requests whose branch starts with `branch_prefix`."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM local_prs WHERE state = ? ORDER BY number ASC",
                (PullRequestState.OPEN.value,),
            ).fetchall()
        prs = [self._row_to_pr(row) for row in rows]
        if branch_prefix:
            prs = [pr for pr in prs if pr.branch_name.startswith(branch_prefix)]
        return prs

    def set_local_commit_status(
        self,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        """Persist or update a local commit status keyed by `(sha, context)`."""
        clean_sha = sha.strip()
        clean_context = context.strip()
        clean_state = state.strip().lower()
        if not clean_sha:
            raise ValueError("Commit SHA cannot be empty")
        if not clean_context:
            raise ValueError("Commit status context cannot be empty")
        if not clean_state:
            raise ValueError("Commit status state cannot be empty")
        now = utc_now_iso()
        with self._write_tx():
            self._conn.execute(
                """
                INSERT INTO local_commit_statuses (
                    sha, context, state, description, target_url, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha, context) DO UPDATE SET
                    state=excluded.state,
                    description=excluded.description,
                    target_url=excluded.target_url,
                    updated_at=excluded.updated_at
                """,
                (clean_sha, clean_context, clean_state, description, target_url, now),
            )

    def list_local_commit_statuses(self, sha: str | None = None) -> list[dict[str, Any]]:
        """List recorded local commit statuses, optionally filtered by commit `sha`."""
        with self._lock:
            if sha is not None:
                rows = self._conn.execute(
                    "SELECT * FROM local_commit_statuses WHERE sha = ? ORDER BY context ASC",
                    (sha.strip(),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM local_commit_statuses ORDER BY sha ASC, context ASC"
                ).fetchall()
        return [
            {
                "sha": str(row["sha"]),
                "context": str(row["context"]),
                "state": str(row["state"]),
                "description": str(row["description"]),
                "target_url": row["target_url"],
                "updated_at": str(row["updated_at"]),
            }
            for row in rows
        ]


class LocalGitAdapter:
    """Offline Git host adapter backed by local branches and isolated `LocalPrStore`."""

    def __init__(
        self,
        repo_root: Path,
        store: LocalPrStore | RuntimeStore | Path,
        *,
        git_bin: str = "git",
        repo_locks: GitRepoLocks | None = None,
        git_timeout_sec: int = DEFAULT_GIT_TIMEOUT_SEC,
        ignored_pending_status_contexts: Iterable[str] = (),
    ) -> None:
        self.repo_root = repo_root
        if isinstance(store, LocalPrStore):
            self.pr_store = store
            self._owns_pr_store = False
        elif isinstance(store, Path):
            self.pr_store = LocalPrStore(store)
            self._owns_pr_store = True
        else:
            self.pr_store = LocalPrStore.for_runtime_store(store)
            self._owns_pr_store = True
        self.store = self.pr_store
        self.git_bin = shutil.which(git_bin) or "/usr/bin/git"
        self.repo_locks = repo_locks or GitRepoLocks()
        self.git_timeout_sec = git_timeout_sec
        self.ignored_pending_status_contexts: frozenset[str] = normalize_ignored_pending_contexts(
            ignored_pending_status_contexts
        )

    def close(self) -> None:
        """Close the owned `LocalPrStore` connection if created by this adapter."""
        if self._owns_pr_store:
            self.pr_store.close()

    def _run_git(
        self,
        args: list[str],
        *,
        check: bool = True,
        extra_env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        effective_timeout = self.git_timeout_sec if timeout_sec is None else timeout_sec
        cmd = [self.git_bin, "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0", *args]
        try:
            proc = subprocess.run(
                cmd,
                cwd=self.repo_root,
                env=build_sanitized_env(extra_env=extra_env),
                capture_output=True,
                text=True,
                timeout=effective_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise LocalGitError(
                f"Local Git operation timed out after {effective_timeout}s ({' '.join(args[:2])})"
            ) from exc
        if check and proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise LocalGitError(f"Local Git operation failed ({' '.join(args)}): {detail}")
        return proc

    def _is_mergeable(self, target_branch: str, branch_name: str) -> bool:
        target_ref = f"refs/heads/{target_branch}"
        head_ref = f"refs/heads/{branch_name}"
        target_ok = self._run_git(
            ["rev-parse", "--verify", target_ref],
            check=False,
        )
        head_ok = self._run_git(
            ["rev-parse", "--verify", head_ref],
            check=False,
        )
        if target_ok.returncode != 0 or head_ok.returncode != 0:
            return False
        merge_tree = self._run_git(
            ["merge-tree", "--write-tree", target_ref, head_ref],
            check=False,
        )
        return merge_tree.returncode == 0

    def ensure_branch(self, *, branch_name: str, base_branch: str) -> str:
        """Ensure local `branch_name` exists, creating it from `base_branch` if missing."""
        check_branch_arg(branch_name)
        check_branch_arg(base_branch)
        with self.repo_locks.git_admin():
            existing = self._run_git(
                ["rev-parse", "--verify", f"refs/heads/{branch_name}"],
                check=False,
            )
            if existing.returncode == 0:
                return existing.stdout.strip()

            base_sha: str | None = None
            for ref in (f"refs/remotes/origin/{base_branch}", f"refs/heads/{base_branch}"):
                proc = self._run_git(["rev-parse", "--verify", ref], check=False)
                if proc.returncode == 0:
                    base_sha = proc.stdout.strip()
                    break
            if base_sha is None:
                raise LocalGitError(
                    f"Base branch {base_branch!r} does not exist in {self.repo_root}"
                )

            create_proc = self._run_git(["branch", branch_name, base_sha], check=False)
            if create_proc.returncode != 0:
                recheck = self._run_git(
                    ["rev-parse", "--verify", f"refs/heads/{branch_name}"],
                    check=False,
                )
                if recheck.returncode == 0:
                    return recheck.stdout.strip()
                detail = create_proc.stderr.strip() or create_proc.stdout.strip()
                raise LocalGitError(
                    f"Failed to create local branch {branch_name!r} from {base_branch!r}: {detail}"
                )
            return base_sha

    def _hydrate_open_pr(self, pr: PullRequestInfo) -> PullRequestInfo:
        mergeable = self._is_mergeable(pr.target_branch, pr.branch_name)
        statuses = self.pr_store.list_local_commit_statuses(sha=pr.head_sha) if pr.head_sha else []
        checks_status, checks_summary = rollup_local_checks(
            pr,
            statuses,
            ignored_pending_status_contexts=self.ignored_pending_status_contexts,
        )
        return pr.model_copy(
            update={
                "mergeable": mergeable,
                "checks_status": checks_status,
                "checks_summary": checks_summary,
            }
        )

    def ensure_pull_request(
        self,
        *,
        spec: SpecContract,
        branch_name: str,
        target_branch: str,
        head_sha: str,
        body: str,
        force_push: bool = True,
        refresh_number: int | None = None,
    ) -> PullRequestInfo:
        """Create or update a local Pull Request record and verify Git mergeability."""
        _ = force_push
        title = f"{spec.id}: {spec.title}"
        pr = self.pr_store.upsert_local_pr(
            spec_id=spec.id,
            branch_name=branch_name,
            target_branch=target_branch,
            title=title,
            body=body,
            head_sha=head_sha,
            refresh_number=refresh_number,
        )
        return self._hydrate_open_pr(pr)

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Load local Pull Request status including real-time mergeability."""
        pr = self.pr_store.get_local_pr(branch_name=branch_name, pr_number=pr_number)
        if pr is None:
            return None
        if pr.state != PullRequestState.OPEN:
            return pr
        return self._hydrate_open_pr(pr)

    def list_open_pull_requests(self, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        """List open local Pull Requests matching `branch_prefix` with live mergeability."""
        prs = self.pr_store.list_open_local_prs(branch_prefix=branch_prefix)
        return [self._hydrate_open_pr(pr) for pr in prs]

    def set_commit_status(
        self,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        """Persist a local commit status in `LocalPrStore`."""
        self.pr_store.set_local_commit_status(
            sha=sha,
            state=state,
            context=context,
            description=description,
            target_url=target_url,
        )

    def get_failed_checks_log(
        self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
    ) -> str:
        """Return a concise local failure summary if local PR checks recorded a failure."""
        if max_bytes <= 0:
            return ""
        pr = self.pr_store.get_local_pr(pr_number=pr_number)
        if pr is None:
            return ""
        wanted_sha = head_sha.strip()
        if wanted_sha and pr.head_sha and pr.head_sha != wanted_sha:
            return ""
        effective_sha = wanted_sha or pr.head_sha
        lines: list[str] = []
        if pr.checks_status == CheckStatus.FAILED and pr.checks_summary.strip():
            lines.append(pr.checks_summary.strip())
        if effective_sha:
            for entry in self.pr_store.list_local_commit_statuses(sha=effective_sha):
                state = str(entry.get("state") or "").strip().lower()
                if state not in _LOCAL_FAILED_STATES:
                    continue
                ctx = str(entry.get("context") or "status").strip() or "status"
                desc = str(entry.get("description") or "").strip()
                line = f"[Local commit status] {ctx} ({state})"
                if desc:
                    line += f": {desc}"
                lines.append(line)
        if not lines:
            return ""
        summary = "\n".join(lines)
        encoded = summary.encode("utf-8")
        if len(encoded) <= max_bytes:
            return summary
        return encoded[:max_bytes].decode("utf-8", errors="ignore")

    def post_comment(self, *, pr_number: int, body: str) -> None:
        """Append a comment to an open local Pull Request record."""
        self.pr_store.append_local_pr_comment(pr_number=pr_number, body=body)

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Mark an open local Pull Request as human-approved."""
        pr = self.pr_store.set_local_pr_approved(pr_number=pr_number, approver=approver)
        return self._hydrate_open_pr(pr)

    def merge_pull_request(
        self,
        *,
        pr_number: int,
        target_branch: str,
        commit_title: str,
        merge_strategy: MergeStrategy = MergeStrategy.SQUASH,
        delete_source_branch: bool = True,
        expected_head_sha: str | None = None,
        expected_target_sha: str | None = None,
    ) -> str:
        """Merge open `pr_number` into `target_branch` using `squash`, `merge`, or `rebase`."""
        if merge_strategy not in {MergeStrategy.SQUASH, MergeStrategy.MERGE, MergeStrategy.REBASE}:
            raise LocalGitError(
                f"MergeStrategy.{merge_strategy.name} ({merge_strategy.value!r}) is not supported "
                "by LocalGitAdapter; use 'squash', 'merge', or 'rebase'."
            )
        with self.repo_locks.merge_branch(target_branch):
            pr = self.pr_store.get_local_pr(pr_number=pr_number)
            if pr is None:
                raise LocalGitError(f"Local Pull Request #{pr_number} does not exist")
            if pr.state != PullRequestState.OPEN:
                raise LocalGitError(
                    f"Cannot merge {pr.state.value} local Pull Request #{pr_number}"
                )

            target_ref = f"refs/heads/{target_branch}"
            with self.repo_locks.git_admin():
                target_sha = self._run_git(["rev-parse", "--verify", target_ref]).stdout.strip()
                if expected_target_sha and target_sha != expected_target_sha:
                    raise LocalGitError("Target changed after trial verification")
                source_sha = self._run_git(
                    ["rev-parse", "--verify", f"refs/heads/{pr.branch_name}"]
                ).stdout.strip()

                if (
                    pr.target_branch != target_branch
                    or (expected_head_sha is not None and source_sha != expected_head_sha)
                    or (pr.head_sha and source_sha != pr.head_sha)
                ):
                    raise LocalGitError(
                        f"PR #{pr_number} target or source head_sha changed before merge"
                    )
                if merge_strategy == MergeStrategy.REBASE:
                    commits = [
                        line.strip()
                        for line in self._run_git(
                            [
                                "rev-list",
                                "--reverse",
                                "--topo-order",
                                "--no-merges",
                                f"{target_sha}..{source_sha}",
                            ]
                        ).stdout.splitlines()
                        if line.strip()
                    ]
                    if not commits:
                        raise LocalGitError(
                            f"No non-merge commits to rebase from "
                            f"{pr.branch_name} onto {target_branch}"
                        )
                    current_tip = target_sha
                    for commit_oid in commits:
                        parents_line = self._run_git(
                            ["rev-list", "--parents", "-n", "1", commit_oid]
                        ).stdout.strip()
                        parent_tokens = parents_line.split()
                        if len(parent_tokens) >= 2:
                            merge_tree_cmd = [
                                "merge-tree",
                                "--write-tree",
                                f"--merge-base={parent_tokens[1]}",
                                current_tip,
                                commit_oid,
                            ]
                        else:
                            # Root commit (0 parents): replay onto current_tip against empty base
                            merge_tree_cmd = [
                                "merge-tree",
                                "--write-tree",
                                "--allow-unrelated-histories",
                                current_tip,
                                commit_oid,
                            ]
                        merge_tree = self._run_git(merge_tree_cmd, check=False)
                        mt_result = classify_merge_tree_write_result(
                            merge_tree.returncode, merge_tree.stdout, merge_tree.stderr
                        )
                        if mt_result.status == "conflict":
                            raise LocalGitError(
                                f"Rebase conflict replaying {commit_oid[:8]} "
                                f"onto {target_branch}: {mt_result.detail}"
                            )
                        if mt_result.status != "clean" or mt_result.tree_oid is None:
                            raise LocalGitError(
                                f"Rebase replay failed replaying {commit_oid[:8]} "
                                f"onto {target_branch}: {mt_result.detail}"
                            )
                        tree_sha = mt_result.tree_oid
                        meta = self._run_git(
                            [
                                "show",
                                "-s",
                                "--date=raw",
                                "--format=%an%x00%ae%x00%ad%x00%B",
                                commit_oid,
                            ]
                        ).stdout
                        parts = meta.split("\x00", 3)
                        author_name = (
                            parts[0].strip()
                            if len(parts) > 0 and parts[0].strip()
                            else "ForgeCruise Merger"
                        )
                        author_email = (
                            parts[1].strip()
                            if len(parts) > 1 and parts[1].strip()
                            else "merger@forgecruise.local"
                        )
                        author_date = parts[2].strip() if len(parts) > 2 else ""
                        commit_msg = (
                            parts[3].strip()
                            if len(parts) > 3 and parts[3].strip()
                            else commit_title
                        )
                        commit_env: dict[str, str] = {
                            "GIT_AUTHOR_NAME": author_name,
                            "GIT_AUTHOR_EMAIL": author_email,
                        }
                        if author_date:
                            commit_env["GIT_AUTHOR_DATE"] = author_date
                        current_tip = self._run_git(
                            [
                                "-c",
                                f"user.name={author_name}",
                                "-c",
                                f"user.email={author_email}",
                                "commit-tree",
                                tree_sha,
                                "-p",
                                current_tip,
                                "-m",
                                commit_msg,
                            ],
                            extra_env=commit_env,
                        ).stdout.strip()
                    merge_sha = current_tip
                else:
                    merge_tree = self._run_git(
                        ["merge-tree", "--write-tree", target_sha, source_sha],
                        check=False,
                    )
                    mt_result = classify_merge_tree_write_result(
                        merge_tree.returncode, merge_tree.stdout, merge_tree.stderr
                    )
                    if mt_result.status == "conflict":
                        raise LocalGitError(
                            f"Merge conflict merging {pr.branch_name} "
                            f"into {target_branch}: {mt_result.detail}"
                        )
                    if mt_result.status != "clean" or mt_result.tree_oid is None:
                        raise LocalGitError(
                            f"Merge failed merging {pr.branch_name} "
                            f"into {target_branch}: {mt_result.detail}"
                        )
                    tree_sha = mt_result.tree_oid

                    parent_args = ["-p", target_sha]
                    if merge_strategy == MergeStrategy.MERGE and source_sha != target_sha:
                        parent_args.extend(["-p", source_sha])

                    merge_sha = self._run_git(
                        [
                            "-c",
                            "user.name=ForgeCruise Merger",
                            "-c",
                            "user.email=merger@forgecruise.local",
                            "commit-tree",
                            tree_sha,
                            *parent_args,
                            "-m",
                            commit_title,
                        ]
                    ).stdout.strip()

                # Execute atomic CAS ref update BEFORE updating working tree so CAS failures
                # never leave a mutated index or working tree behind.
                self._run_git(["update-ref", target_ref, merge_sha, target_sha])

                head_symref = self._run_git(
                    ["symbolic-ref", "-q", "HEAD"],
                    check=False,
                ).stdout.strip()

                if head_symref == target_ref:
                    try:
                        self._run_git(["read-tree", "-u", "-m", target_sha, merge_sha])
                    except GitHostError:
                        self._run_git(["update-ref", target_ref, target_sha, merge_sha])
                        raise

                if (
                    delete_source_branch
                    and pr.branch_name
                    and pr.branch_name != target_branch
                    and head_symref != f"refs/heads/{pr.branch_name}"
                ):
                    self._run_git(
                        ["update-ref", "-d", f"refs/heads/{pr.branch_name}", source_sha],
                        check=False,
                    )

            self.pr_store.set_local_pr_merged(pr_number=pr_number, merge_sha=merge_sha)
            return merge_sha
