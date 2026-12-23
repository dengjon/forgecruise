"""SQLite-backed local Pull Request and commit-status persistence for `local` host mode."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from forgecruise.models import CheckStatus, PullRequestInfo, PullRequestState, utc_now_iso
from forgecruise.store.events_mixin import _EventsMixin


class _LocalPrMixin(_EventsMixin):
    """Local PR table and commit-status persistence backing `LocalGitAdapter`."""

    @staticmethod
    def _row_to_pr(row: sqlite3.Row) -> PullRequestInfo:
        number = int(row["number"])
        return PullRequestInfo(
            number=number,
            url=f"local://pr/{number}",
            branch_name=row["branch_name"],
            target_branch=row["target_branch"],
            head_sha=row["head_sha"],
            state=PullRequestState(row["state"]),
            approved=bool(row["approved"]),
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
    ) -> PullRequestInfo:
        """Create or update an offline simulated Pull Request record."""
        now = utc_now_iso()
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT * FROM local_prs WHERE branch_name = ?",
                (branch_name,),
            ).fetchone()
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

    def append_local_pr_comment(self, *, pr_number: int, body: str) -> None:
        """Record a review/verification comment on an offline Pull Request."""
        now = utc_now_iso()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT comments_json FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Local PR #{pr_number} not found")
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
        """Mark an offline Pull Request as approved by a human reviewer."""
        now = utc_now_iso()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE local_prs SET approved=1, approver=?, updated_at=? WHERE number=?",
                (approver, now, pr_number),
            )
            row = self._conn.execute(
                "SELECT * FROM local_prs WHERE number = ?", (pr_number,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Local PR #{pr_number} not found")
        return self._row_to_pr(row)

    def set_local_pr_merged(self, *, pr_number: int, merge_sha: str) -> PullRequestInfo:
        """Mark an offline Pull Request as merged with `merge_sha`."""
        now = utc_now_iso()
        with self._lock, self._conn:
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
        if row is None:
            raise KeyError(f"Local PR #{pr_number} not found")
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
        with self._lock, self._conn:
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
