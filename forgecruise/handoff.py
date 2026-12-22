"""Platform-agnostic `fc/state` Git handoff channel and control-plane sync helpers."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    state_dir_path,
)
from forgecruise.models import HandoffEnvelope, HandoffStage, HandoffState

_ORPHAN_ROOT_ENV: dict[str, str] = {
    "GIT_AUTHOR_NAME": "ForgeCruise State",
    "GIT_AUTHOR_EMAIL": "state@forgecruise.local",
    "GIT_AUTHOR_DATE": "1970-01-01T00:00:00Z",
    "GIT_COMMITTER_NAME": "ForgeCruise State",
    "GIT_COMMITTER_EMAIL": "state@forgecruise.local",
    "GIT_COMMITTER_DATE": "1970-01-01T00:00:00Z",
}

_ACTIVE_CLAIM_STATES: frozenset[HandoffState] = frozenset(
    {
        HandoffState.CLAIMING,
        HandoffState.RUNNING,
        HandoffState.CONVERGING,
        HandoffState.READY_FOR_CONVERGE,
    }
)


class HandoffError(RuntimeError):
    """Raised when `fc/state` handoff operations or control-plane Git sync fail."""


class ClaimConflictError(HandoffError):
    """Raised when another active unexpired host already owns a Spec claim."""

    def __init__(
        self,
        message: str,
        *,
        spec_id: str | None = None,
        existing_envelope: HandoffEnvelope | None = None,
        owner_host: str | None = None,
    ) -> None:
        super().__init__(message)
        self.spec_id = spec_id
        self.existing_envelope = existing_envelope
        self.owner_host = owner_host or (
            existing_envelope.executor_host if existing_envelope is not None else None
        )


class ControlPlaneSyncResult(BaseModel):
    """Structured outcome returned by `ControlPlaneSyncer.sync_specs_branch`."""

    model_config = ConfigDict(extra="forbid")

    status: Literal[
        "updated",
        "up_to_date",
        "skipped_no_remote",
        "skipped_dirty",
        "skipped_detached",
        "skipped_diverged",
    ]
    branch: str | None = None
    before_sha: str | None = None
    after_sha: str | None = None
    reason: str = ""


class ArchivePushResult(BaseModel):
    """Structured outcome returned by `ControlPlaneSyncer.commit_and_push_archive`."""

    model_config = ConfigDict(extra="forbid")

    spec_id: str
    committed: bool
    pushed: bool
    commit_sha: str | None = None
    staged_paths: list[str] = Field(default_factory=list)
    reason: str = ""


def handoff_worktree_path(control_root: Path) -> Path:
    """Return the dedicated gitignored worktree path `.forgecruise/state/handoff-worktree`."""
    return state_dir_path(control_root) / "handoff-worktree"


def parse_iso_utc(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp string into a timezone-aware UTC `datetime`."""
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _git_subprocess_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build a non-interactive Git subprocess environment with repository overrides stripped."""
    env = dict(os.environ)
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        ENV_GITHUB_APP_PRIVATE_KEY,
        ENV_GITHUB_APP_PRIVATE_KEY_B64,
        ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    ):
        env.pop(key, None)
    if extra_env:
        env.update(extra_env)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("LANG", "C.UTF-8")
    return env


def _is_envelope_expired(
    envelope: HandoffEnvelope,
    *,
    stale_after_sec: int,
    now: datetime | None = None,
) -> bool:
    if stale_after_sec <= 0:
        return True
    updated_dt = parse_iso_utc(envelope.updated_at)
    if updated_dt is None:
        return True
    current = now if now is not None else datetime.now(UTC)
    return (current - updated_dt).total_seconds() >= stale_after_sec


def _can_claim_over(
    existing: HandoffEnvelope | None,
    incoming: HandoffEnvelope,
    *,
    stale_after_sec: int,
    allow_same_host_reclaim: bool,
    now: datetime | None = None,
) -> bool:
    """Return True if `incoming` is permitted to claim over `existing`."""
    if existing is None:
        return True
    if existing.state not in _ACTIVE_CLAIM_STATES:
        return True
    if (
        existing.state == HandoffState.READY_FOR_CONVERGE
        and incoming.stage == HandoffStage.CONVERGE
    ):
        return True
    if _is_envelope_expired(existing, stale_after_sec=stale_after_sec, now=now):
        return True
    return bool(allow_same_host_reclaim and existing.executor_host == incoming.executor_host)


def _can_publish_over(
    existing: HandoffEnvelope | None,
    incoming: HandoffEnvelope,
) -> bool:
    """Return True if `incoming` is permitted to overwrite a concurrently updated `existing`."""
    if existing is None:
        return True
    if existing.executor_host == incoming.executor_host:
        return True
    return existing.state == HandoffState.READY_FOR_CONVERGE and incoming.stage in {
        HandoffStage.CONVERGE,
        HandoffStage.DONE,
    }


def _render_envelope_json(envelope: HandoffEnvelope) -> str:
    payload = envelope.model_dump(mode="json")
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _parse_envelope_json(raw: str, *, source: str) -> HandoffEnvelope:
    try:
        return HandoffEnvelope.model_validate_json(raw)
    except ValidationError as exc:
        raise HandoffError(f"Invalid handoff envelope JSON at {source}: {exc}") from exc


def _matches_spec_dir_name(dir_name: str, spec_id: str) -> bool:
    upper_name = dir_name.upper()
    return upper_name == spec_id or upper_name.startswith(f"{spec_id}-")


class GitStateChannel:
    """Platform-agnostic `fc/state` orphan-branch handoff channel backed by an isolated worktree."""

    def __init__(
        self,
        control_root: Path,
        *,
        handoff_branch: str = "fc/state",
        remote_name: str = "origin",
        worktree_path: Path | None = None,
        single_repo: bool = False,
        git_bin: str = "git",
        author_name: str = "ForgeCruise State",
        author_email: str = "state@forgecruise.local",
        max_retries: int = 3,
    ) -> None:
        self.control_root = control_root.resolve()
        self.handoff_branch = handoff_branch.strip()
        if not self.handoff_branch:
            raise HandoffError("handoff_branch cannot be empty")
        self.remote_name = remote_name.strip() or "origin"
        self.worktree_path = (
            worktree_path.resolve()
            if worktree_path is not None
            else handoff_worktree_path(self.control_root)
        )
        self.single_repo = single_repo
        self.git_bin = shutil.which(git_bin) or "/usr/bin/git"
        self.author_name = author_name
        self.author_email = author_email
        self.max_retries = max(0, max_retries)
        self._lock = threading.RLock()

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        check: bool = True,
        extra_env: dict[str, str] | None = None,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [self.git_bin, "-c", "core.hooksPath=/dev/null", *args]
        proc = subprocess.run(
            cmd,
            cwd=cwd or self.control_root,
            env=_git_subprocess_env(extra_env),
            input=input_text,
            capture_output=True,
            text=True,
            check=False,
        )
        if check and proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise HandoffError(f"Git handoff command failed ({' '.join(args[:3])}): {detail}")
        return proc

    def _has_remote(self) -> bool:
        proc = self._run_git(["remote", "get-url", self.remote_name], check=False)
        return proc.returncode == 0 and bool(proc.stdout.strip())

    def _remote_ref(self) -> str:
        return f"refs/remotes/{self.remote_name}/{self.handoff_branch}"

    def _local_ref(self) -> str:
        return f"refs/heads/{self.handoff_branch}"

    def _ref_exists(self, ref: str) -> bool:
        return self._run_git(["rev-parse", "--verify", ref], check=False).returncode == 0

    def _fetch_remote_branch(self) -> bool:
        """Fetch `handoff_branch` from remote if it exists; return False when absent."""
        if not self._has_remote():
            return False
        ls_proc = self._run_git(
            ["ls-remote", "--heads", self.remote_name, f"refs/heads/{self.handoff_branch}"],
            check=False,
        )
        if ls_proc.returncode != 0:
            detail = (
                ls_proc.stderr.strip() or ls_proc.stdout.strip() or f"exit {ls_proc.returncode}"
            )
            raise HandoffError(f"Failed to query remote {self.remote_name!r}: {detail}")
        if not ls_proc.stdout.strip():
            return False
        self._run_git(
            [
                "fetch",
                self.remote_name,
                f"+refs/heads/{self.handoff_branch}:{self._remote_ref()}",
            ],
            check=True,
        )
        return True

    def _create_empty_orphan_branch(self) -> str:
        """Create deterministic empty-tree orphan root commit without touching main/master."""
        empty_tree = self._run_git(["mktree"], input_text="", check=True).stdout.strip()
        root_sha = self._run_git(
            [
                "commit-tree",
                empty_tree,
                "-m",
                f"chore({self.handoff_branch}): initialize handoff state branch",
            ],
            extra_env=_ORPHAN_ROOT_ENV,
            check=True,
        ).stdout.strip()
        self._run_git(["update-ref", self._local_ref(), root_sha], check=True)
        return root_sha

    def _is_valid_worktree(self) -> bool:
        if not self.worktree_path.is_dir() or not (self.worktree_path / ".git").exists():
            return False
        proc = self._run_git(
            ["rev-parse", "--abbrev-ref", "HEAD"],
            cwd=self.worktree_path,
            check=False,
        )
        return proc.returncode == 0 and proc.stdout.strip() == self.handoff_branch

    def ensure_worktree(self, *, fetch: bool = True) -> Path:
        """Ensure the isolated `.forgecruise/state/handoff-worktree` exists on `handoff_branch`."""
        with self._lock:
            if self._is_valid_worktree():
                return self.worktree_path

            self.worktree_path.parent.mkdir(parents=True, exist_ok=True)
            if self.worktree_path.exists():
                self._run_git(
                    ["worktree", "remove", "--force", str(self.worktree_path)],
                    check=False,
                )
                if self.worktree_path.exists():
                    shutil.rmtree(self.worktree_path, ignore_errors=True)
            self._run_git(["worktree", "prune"], check=False)

            remote_exists = (
                self._fetch_remote_branch() if fetch else self._ref_exists(self._remote_ref())
            )
            local_exists = self._ref_exists(self._local_ref())

            if local_exists:
                self._run_git(
                    ["worktree", "add", str(self.worktree_path), self.handoff_branch],
                    check=True,
                )
            elif remote_exists:
                self._run_git(
                    [
                        "worktree",
                        "add",
                        "-B",
                        self.handoff_branch,
                        str(self.worktree_path),
                        self._remote_ref(),
                    ],
                    check=True,
                )
            else:
                self._create_empty_orphan_branch()
                self._run_git(
                    ["worktree", "add", str(self.worktree_path), self.handoff_branch],
                    check=True,
                )

            return self.worktree_path

    def envelope_rel_path(self, project_id: str | None, spec_id: str) -> Path:
        """Return deterministic JSON relative path for `(project_id, spec_id)` inside `fc/state`."""
        clean_spec = spec_id.strip().upper()
        if not clean_spec or "/" in clean_spec or "\\" in clean_spec or ".." in clean_spec:
            raise HandoffError(f"Invalid spec_id for handoff envelope path: {spec_id!r}")
        clean_project = (project_id or "").strip()
        if self.single_repo or not clean_project:
            return Path("specs") / f"{clean_spec}.json"
        if "/" in clean_project or "\\" in clean_project or ".." in clean_project:
            raise HandoffError(f"Invalid project_id for handoff envelope path: {project_id!r}")
        return Path("projects") / clean_project / "specs" / f"{clean_spec}.json"

    def pull(self) -> bool:
        """Fetch and fast-forward/rebase the isolated `fc/state` worktree from `origin`."""
        with self._lock:
            self.ensure_worktree(fetch=False)
            if not self._has_remote():
                return False
            if not self._fetch_remote_branch():
                return False

            remote_ref = self._remote_ref()
            local_sha = self._run_git(
                ["rev-parse", "HEAD"], cwd=self.worktree_path, check=True
            ).stdout.strip()
            remote_sha = self._run_git(
                ["rev-parse", remote_ref], cwd=self.worktree_path, check=True
            ).stdout.strip()
            if local_sha == remote_sha:
                return True

            is_anc = self._run_git(
                ["merge-base", "--is-ancestor", local_sha, remote_sha],
                cwd=self.worktree_path,
                check=False,
            )
            if is_anc.returncode == 0:
                self._run_git(
                    ["reset", "--hard", remote_ref],
                    cwd=self.worktree_path,
                    check=True,
                )
                return True

            rebase_proc = self._run_git(
                ["rebase", remote_ref],
                cwd=self.worktree_path,
                check=False,
            )
            if rebase_proc.returncode != 0:
                self._run_git(["rebase", "--abort"], cwd=self.worktree_path, check=False)
                detail = (
                    rebase_proc.stderr.strip()
                    or rebase_proc.stdout.strip()
                    or f"exit {rebase_proc.returncode}"
                )
                raise HandoffError(
                    f"Failed to rebase {self.handoff_branch!r} onto {remote_ref}: {detail}"
                )
            return True

    def _read_worktree_envelope(self, rel_path: Path) -> HandoffEnvelope | None:
        abs_path = self.worktree_path / rel_path
        if not abs_path.is_file():
            return None
        return _parse_envelope_json(abs_path.read_text(encoding="utf-8"), source=str(abs_path))

    def _readonly_ref(self) -> str | None:
        for ref in (self._local_ref(), self._remote_ref()):
            if self._ref_exists(ref):
                return ref
        return None

    def _matches_project_filter(self, posix_path: str, project_id: str | None) -> bool:
        if not posix_path.endswith(".json"):
            return False
        parts = Path(posix_path).parts
        if self.single_repo:
            return len(parts) == 2 and parts[0] == "specs"
        clean_project = (project_id or "").strip()
        if clean_project:
            return (
                len(parts) == 4
                and parts[0] == "projects"
                and parts[1] == clean_project
                and parts[2] == "specs"
            )
        return (len(parts) == 2 and parts[0] == "specs") or (
            len(parts) == 4 and parts[0] == "projects" and parts[2] == "specs"
        )

    def list_envelopes(
        self,
        project_id: str | None = None,
        *,
        pull_first: bool = False,
    ) -> list[HandoffEnvelope]:
        """List envelopes from local `fc/state` (strictly read-only unless `pull_first=True`)."""
        with self._lock:
            if pull_first:
                self.pull()

            envelopes: list[HandoffEnvelope] = []
            if self._is_valid_worktree():
                candidate_files: list[Path] = []
                if self.single_repo:
                    specs_dir = self.worktree_path / "specs"
                    if specs_dir.is_dir():
                        candidate_files.extend(sorted(specs_dir.glob("*.json")))
                elif project_id is not None and project_id.strip():
                    proj_specs = self.worktree_path / "projects" / project_id.strip() / "specs"
                    if proj_specs.is_dir():
                        candidate_files.extend(sorted(proj_specs.glob("*.json")))
                else:
                    root_specs = self.worktree_path / "specs"
                    if root_specs.is_dir():
                        candidate_files.extend(sorted(root_specs.glob("*.json")))
                    projects_dir = self.worktree_path / "projects"
                    if projects_dir.is_dir():
                        for proj_dir in sorted(projects_dir.iterdir(), key=lambda p: p.name):
                            proj_specs = proj_dir / "specs"
                            if proj_specs.is_dir():
                                candidate_files.extend(sorted(proj_specs.glob("*.json")))

                for file_path in candidate_files:
                    if file_path.is_file():
                        envelopes.append(
                            _parse_envelope_json(
                                file_path.read_text(encoding="utf-8"),
                                source=str(file_path),
                            )
                        )
            else:
                ref = self._readonly_ref()
                if ref is None:
                    return []
                tree_proc = self._run_git(
                    ["ls-tree", "-r", "--name-only", ref],
                    check=False,
                )
                if tree_proc.returncode != 0:
                    return []
                for line in sorted(tree_proc.stdout.splitlines()):
                    rel_posix = line.strip()
                    if not rel_posix or not self._matches_project_filter(rel_posix, project_id):
                        continue
                    blob_proc = self._run_git(["show", f"{ref}:{rel_posix}"], check=False)
                    if blob_proc.returncode == 0:
                        envelopes.append(
                            _parse_envelope_json(blob_proc.stdout, source=f"{ref}:{rel_posix}")
                        )

            envelopes.sort(key=lambda item: (item.project_id, item.spec_id))
            return envelopes

    def get_envelope(
        self,
        project_id: str | None,
        spec_id: str,
        *,
        pull_first: bool = False,
    ) -> HandoffEnvelope | None:
        """Read a single `HandoffEnvelope` (strictly read-only unless `pull_first=True`)."""
        with self._lock:
            if pull_first:
                self.pull()
            rel_path = self.envelope_rel_path(project_id, spec_id)
            if self._is_valid_worktree():
                return self._read_worktree_envelope(rel_path)

            ref = self._readonly_ref()
            if ref is None:
                return None
            blob_proc = self._run_git(["show", f"{ref}:{rel_path.as_posix()}"], check=False)
            if blob_proc.returncode != 0:
                return None
            return _parse_envelope_json(
                blob_proc.stdout,
                source=f"{ref}:{rel_path.as_posix()}",
            )

    def _commit_rel_path(self, rel_path: Path, message: str, *, removed: bool = False) -> bool:
        """Stage and commit `rel_path` inside the isolated worktree; return True if committed."""
        if removed:
            self._run_git(
                ["rm", "-f", "--ignore-unmatch", "--", rel_path.as_posix()],
                cwd=self.worktree_path,
                check=True,
            )
            abs_path = self.worktree_path / rel_path
            if abs_path.exists():
                abs_path.unlink()
        else:
            self._run_git(
                ["add", "--", rel_path.as_posix()],
                cwd=self.worktree_path,
                check=True,
            )

        diff_proc = self._run_git(
            ["diff", "--cached", "--quiet", "--", rel_path.as_posix()],
            cwd=self.worktree_path,
            check=False,
        )
        if diff_proc.returncode == 0:
            return False

        self._run_git(
            [
                "-c",
                f"user.name={self.author_name}",
                "-c",
                f"user.email={self.author_email}",
                "commit",
                "-m",
                message,
            ],
            cwd=self.worktree_path,
            check=True,
        )
        return True

    def _write_and_commit_envelope(
        self,
        rel_path: Path,
        envelope: HandoffEnvelope,
        message: str,
    ) -> bool:
        abs_path = self.worktree_path / rel_path
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        abs_path.write_text(_render_envelope_json(envelope), encoding="utf-8")
        return self._commit_rel_path(rel_path, message, removed=False)

    def _conflicted_files(self) -> set[str]:
        proc = self._run_git(
            ["diff", "--name-only", "--diff-filter=U"],
            cwd=self.worktree_path,
            check=False,
        )
        return {line.strip() for line in proc.stdout.splitlines() if line.strip()}

    def _push_once(self) -> subprocess.CompletedProcess[str]:
        return self._run_git(
            [
                "push",
                self.remote_name,
                f"HEAD:refs/heads/{self.handoff_branch}",
            ],
            cwd=self.worktree_path,
            check=False,
        )

    def _reset_worktree_to_remote(self, *, fallback_sha: str | None = None) -> None:
        self._run_git(["rebase", "--abort"], cwd=self.worktree_path, check=False)
        if self._ref_exists(self._remote_ref()):
            self._run_git(
                ["reset", "--hard", self._remote_ref()],
                cwd=self.worktree_path,
                check=True,
            )
            self._run_git(["clean", "-fd"], cwd=self.worktree_path, check=False)
        elif fallback_sha is not None and self._ref_exists(fallback_sha):
            self._run_git(
                ["reset", "--hard", fallback_sha],
                cwd=self.worktree_path,
                check=True,
            )
            self._run_git(["clean", "-fd"], cwd=self.worktree_path, check=False)

    def _head_sha(self) -> str:
        return self._run_git(
            ["rev-parse", "HEAD"],
            cwd=self.worktree_path,
            check=True,
        ).stdout.strip()

    def _rev_parse(self, ref: str) -> str:
        return self._run_git(
            ["rev-parse", ref],
            cwd=self.worktree_path,
            check=True,
        ).stdout.strip()

    def _path_changed_between(self, from_sha: str, to_sha: str, rel_posix: str) -> bool:
        proc = self._run_git(
            ["diff", "--quiet", from_sha, to_sha, "--", rel_posix],
            cwd=self.worktree_path,
            check=False,
        )
        if proc.returncode == 0:
            return False
        if proc.returncode == 1:
            return True
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise HandoffError(
            f"Failed to compare {rel_posix} between {from_sha[:8]} and {to_sha[:8]}: {detail}"
        )

    def _remote_modified_path(self, base_sha: str, remote_sha: str, rel_posix: str) -> bool:
        """Return True if `remote_sha` modified `rel_posix` relative to `base_sha` or merge-base."""
        if self._path_changed_between(base_sha, remote_sha, rel_posix):
            return True
        mb_proc = self._run_git(
            ["merge-base", base_sha, remote_sha],
            cwd=self.worktree_path,
            check=False,
        )
        if mb_proc.returncode != 0:
            return True
        mb_sha = mb_proc.stdout.strip()
        if mb_sha and mb_sha != base_sha:
            return self._path_changed_between(mb_sha, remote_sha, rel_posix)
        return False

    def _resolve_claim_remote_change(
        self,
        *,
        rel_path: Path,
        envelope: HandoffEnvelope,
        commit_msg: str,
        stale_after_sec: int,
        allow_same_host_reclaim: bool,
    ) -> str:
        """Reset to `remote_ref`, re-evaluate `_can_claim_over`, and re-commit or raise."""
        self._reset_worktree_to_remote()
        new_base_sha = self._head_sha()
        remote_existing = self._read_worktree_envelope(rel_path)
        if not _can_claim_over(
            remote_existing,
            envelope,
            stale_after_sec=stale_after_sec,
            allow_same_host_reclaim=allow_same_host_reclaim,
        ):
            winner_host = (
                remote_existing.executor_host if remote_existing is not None else "unknown"
            )
            raise ClaimConflictError(
                f"Concurrent claim conflict for {envelope.spec_id}; "
                f"already owned by {winner_host!r}",
                spec_id=envelope.spec_id,
                existing_envelope=remote_existing,
            )
        self._write_and_commit_envelope(rel_path, envelope, commit_msg)
        return new_base_sha

    def _resolve_publish_remote_change(
        self,
        *,
        rel_path: Path,
        envelope: HandoffEnvelope,
        commit_msg: str,
    ) -> str:
        """Reset to `remote_ref`, check ownership/takeover rules, and re-commit or raise."""
        self._reset_worktree_to_remote()
        new_base_sha = self._head_sha()
        remote_existing = self._read_worktree_envelope(rel_path)
        if _can_publish_over(remote_existing, envelope):
            self._write_and_commit_envelope(rel_path, envelope, commit_msg)
            return new_base_sha
        assert remote_existing is not None
        raise ClaimConflictError(
            f"Concurrent publish conflict for {envelope.spec_id}; "
            f"owned by {remote_existing.executor_host!r}",
            spec_id=envelope.spec_id,
            existing_envelope=remote_existing,
        )

    def claim_spec(
        self,
        envelope: HandoffEnvelope,
        *,
        stale_after_sec: int = 7200,
        allow_same_host_reclaim: bool = False,
    ) -> HandoffEnvelope:
        """Atomically claim a Spec on `fc/state` with up to `max_retries` rebase retries."""
        with self._lock:
            self.ensure_worktree(fetch=False)
            has_remote = self._has_remote()
            if has_remote:
                self.pull()

            rel_path = self.envelope_rel_path(envelope.project_id, envelope.spec_id)
            rel_posix = rel_path.as_posix()
            existing = self._read_worktree_envelope(rel_path)
            if not _can_claim_over(
                existing,
                envelope,
                stale_after_sec=stale_after_sec,
                allow_same_host_reclaim=allow_same_host_reclaim,
            ):
                assert existing is not None
                raise ClaimConflictError(
                    f"Spec {envelope.spec_id} is already claimed by {existing.executor_host!r} "
                    f"(state={existing.state.value}, updated_at={existing.updated_at})",
                    spec_id=envelope.spec_id,
                    existing_envelope=existing,
                )

            base_sha = self._head_sha()
            commit_msg = (
                f"fc(state): claim {envelope.spec_id} by {envelope.executor_host} "
                f"({envelope.stage.value}/{envelope.state.value})"
            )
            completed = False
            try:
                self._write_and_commit_envelope(rel_path, envelope, commit_msg)

                if not has_remote:
                    completed = True
                    return envelope

                last_error = ""
                for attempt in range(self.max_retries + 1):
                    push_proc = self._push_once()
                    if push_proc.returncode == 0:
                        completed = True
                        return envelope

                    last_error = (
                        push_proc.stderr.strip()
                        or push_proc.stdout.strip()
                        or f"exit {push_proc.returncode}"
                    )
                    if attempt >= self.max_retries:
                        break

                    if not self._fetch_remote_branch():
                        raise HandoffError(
                            f"Failed to push claim for {envelope.spec_id} to "
                            f"{self.remote_name}/{self.handoff_branch}: {last_error}"
                        )

                    remote_ref = self._remote_ref()
                    remote_sha = self._rev_parse(remote_ref)
                    if self._remote_modified_path(base_sha, remote_sha, rel_posix):
                        base_sha = self._resolve_claim_remote_change(
                            rel_path=rel_path,
                            envelope=envelope,
                            commit_msg=commit_msg,
                            stale_after_sec=stale_after_sec,
                            allow_same_host_reclaim=allow_same_host_reclaim,
                        )
                        continue

                    rebase_proc = self._run_git(
                        ["rebase", remote_ref],
                        cwd=self.worktree_path,
                        check=False,
                    )
                    if rebase_proc.returncode == 0:
                        base_sha = remote_sha
                        continue

                    conflicts = self._conflicted_files()
                    if rel_posix in conflicts:
                        base_sha = self._resolve_claim_remote_change(
                            rel_path=rel_path,
                            envelope=envelope,
                            commit_msg=commit_msg,
                            stale_after_sec=stale_after_sec,
                            allow_same_host_reclaim=allow_same_host_reclaim,
                        )
                        continue

                    detail = rebase_proc.stderr.strip() or rebase_proc.stdout.strip() or last_error
                    raise HandoffError(f"Rebase failed while claiming {envelope.spec_id}: {detail}")

                raise HandoffError(
                    f"Exhausted {self.max_retries} rebase retries pushing claim for "
                    f"{envelope.spec_id}: {last_error}"
                )
            finally:
                if not completed:
                    self._reset_worktree_to_remote(fallback_sha=base_sha)

    def publish_envelope(self, envelope: HandoffEnvelope) -> HandoffEnvelope:
        """Publish an updated envelope (running, Dispatch failure, or handoff) to `fc/state`."""
        with self._lock:
            self.ensure_worktree(fetch=False)
            has_remote = self._has_remote()
            if has_remote:
                self.pull()

            rel_path = self.envelope_rel_path(envelope.project_id, envelope.spec_id)
            rel_posix = rel_path.as_posix()
            base_sha = self._head_sha()
            commit_msg = (
                f"fc(state): {envelope.spec_id} -> {envelope.stage.value}/{envelope.state.value} "
                f"({envelope.executor_host})"
            )
            completed = False
            try:
                self._write_and_commit_envelope(rel_path, envelope, commit_msg)

                if not has_remote:
                    completed = True
                    return envelope

                last_error = ""
                for attempt in range(self.max_retries + 1):
                    push_proc = self._push_once()
                    if push_proc.returncode == 0:
                        completed = True
                        return envelope

                    last_error = (
                        push_proc.stderr.strip()
                        or push_proc.stdout.strip()
                        or f"exit {push_proc.returncode}"
                    )
                    if attempt >= self.max_retries:
                        break

                    if not self._fetch_remote_branch():
                        raise HandoffError(
                            f"Failed to push envelope for {envelope.spec_id}: {last_error}"
                        )

                    remote_ref = self._remote_ref()
                    remote_sha = self._rev_parse(remote_ref)
                    if self._remote_modified_path(base_sha, remote_sha, rel_posix):
                        base_sha = self._resolve_publish_remote_change(
                            rel_path=rel_path,
                            envelope=envelope,
                            commit_msg=commit_msg,
                        )
                        continue

                    rebase_proc = self._run_git(
                        ["rebase", remote_ref],
                        cwd=self.worktree_path,
                        check=False,
                    )
                    if rebase_proc.returncode == 0:
                        base_sha = remote_sha
                        continue

                    conflicts = self._conflicted_files()
                    if rel_posix in conflicts:
                        base_sha = self._resolve_publish_remote_change(
                            rel_path=rel_path,
                            envelope=envelope,
                            commit_msg=commit_msg,
                        )
                        continue

                    detail = rebase_proc.stderr.strip() or rebase_proc.stdout.strip() or last_error
                    raise HandoffError(
                        f"Rebase failed while publishing {envelope.spec_id}: {detail}"
                    )

                raise HandoffError(
                    f"Exhausted {self.max_retries} rebase retries publishing {envelope.spec_id}: "
                    f"{last_error}"
                )
            finally:
                if not completed:
                    self._reset_worktree_to_remote(fallback_sha=base_sha)

    def clear_envelope(self, project_id: str | None, spec_id: str) -> bool:
        """Remove an obsolete envelope file after terminal merge/archive; return True if removed."""
        with self._lock:
            self.ensure_worktree(fetch=False)
            has_remote = self._has_remote()
            if has_remote:
                self.pull()

            clean_spec = spec_id.strip().upper()
            rel_path = self.envelope_rel_path(project_id, clean_spec)
            rel_posix = rel_path.as_posix()
            abs_path = self.worktree_path / rel_path
            if not abs_path.exists():
                return False

            base_sha = self._head_sha()
            commit_msg = f"fc(state): clear {clean_spec}"
            completed = False
            try:
                committed = self._commit_rel_path(rel_path, commit_msg, removed=True)
                if not committed:
                    completed = True
                    return False

                if not has_remote:
                    completed = True
                    return True

                last_error = ""
                for attempt in range(self.max_retries + 1):
                    push_proc = self._push_once()
                    if push_proc.returncode == 0:
                        completed = True
                        return True

                    last_error = (
                        push_proc.stderr.strip()
                        or push_proc.stdout.strip()
                        or f"exit {push_proc.returncode}"
                    )
                    if attempt >= self.max_retries:
                        break

                    if not self._fetch_remote_branch():
                        raise HandoffError(
                            f"Failed to push envelope clear for {clean_spec}: {last_error}"
                        )

                    remote_ref = self._remote_ref()
                    remote_sha = self._rev_parse(remote_ref)
                    if self._remote_modified_path(base_sha, remote_sha, rel_posix):
                        self._reset_worktree_to_remote(fallback_sha=base_sha)
                        base_sha = self._head_sha()
                        if not abs_path.exists():
                            completed = True
                            return True
                        self._commit_rel_path(rel_path, commit_msg, removed=True)
                        continue

                    rebase_proc = self._run_git(
                        ["rebase", remote_ref],
                        cwd=self.worktree_path,
                        check=False,
                    )
                    if rebase_proc.returncode == 0:
                        base_sha = remote_sha
                        continue

                    conflicts = self._conflicted_files()
                    if rel_posix in conflicts:
                        self._reset_worktree_to_remote(fallback_sha=base_sha)
                        base_sha = self._head_sha()
                        if not abs_path.exists():
                            completed = True
                            return True
                        self._commit_rel_path(rel_path, commit_msg, removed=True)
                        continue

                    detail = rebase_proc.stderr.strip() or rebase_proc.stdout.strip() or last_error
                    raise HandoffError(f"Rebase failed while clearing {clean_spec}: {detail}")

                raise HandoffError(
                    f"Exhausted {self.max_retries} rebase retries clearing {clean_spec}: "
                    f"{last_error}"
                )
            finally:
                if not completed:
                    self._reset_worktree_to_remote(fallback_sha=base_sha)


class ControlPlaneSyncer:
    """Safe control-plane `main`/`master` fast-forward sync and Spec archive commit-push helper."""

    def __init__(
        self,
        control_root: Path,
        *,
        specs_root: Path | None = None,
        remote_name: str = "origin",
        branch: str | None = None,
        git_bin: str = "git",
        author_name: str = "ForgeCruise Sync",
        author_email: str = "sync@forgecruise.local",
        max_retries: int = 3,
    ) -> None:
        self.control_root = control_root.resolve()
        self.specs_root = (
            specs_root.resolve() if specs_root is not None else (self.control_root / "specs")
        )
        self.remote_name = remote_name.strip() or "origin"
        self.branch = branch.strip() if branch and branch.strip() else None
        self.git_bin = shutil.which(git_bin) or "/usr/bin/git"
        self.author_name = author_name
        self.author_email = author_email
        self.max_retries = max(0, max_retries)
        self._lock = threading.RLock()

    def _run_git(
        self,
        args: list[str],
        *,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [self.git_bin, "-c", "core.hooksPath=/dev/null", *args]
        proc = subprocess.run(
            cmd,
            cwd=self.control_root,
            env=_git_subprocess_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if check and proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise HandoffError(f"Control-plane Git command failed ({' '.join(args[:3])}): {detail}")
        return proc

    def _has_remote(self) -> bool:
        proc = self._run_git(["remote", "get-url", self.remote_name], check=False)
        return proc.returncode == 0 and bool(proc.stdout.strip())

    def _current_branch(self) -> str | None:
        proc = self._run_git(["symbolic-ref", "--short", "HEAD"], check=False)
        if proc.returncode != 0:
            return None
        name = proc.stdout.strip()
        return name or None

    def _head_sha(self) -> str | None:
        proc = self._run_git(["rev-parse", "HEAD"], check=False)
        if proc.returncode != 0:
            return None
        sha = proc.stdout.strip()
        return sha or None

    def _dirty_entries(self) -> list[str]:
        proc = self._run_git(["status", "--porcelain"], check=True)
        dirty: list[str] = []
        for raw_line in proc.stdout.splitlines():
            if not raw_line.strip():
                continue
            status_code = raw_line[:2]
            path_part = raw_line[3:].strip()
            # Never treat ephemeral `.forgecruise/state/` runtime artifacts as dirty
            if status_code == "??" and (
                path_part == ".forgecruise/state/"
                or path_part.startswith(".forgecruise/state/")
                or path_part == ".forgecruise/"
            ):
                if path_part == ".forgecruise/":
                    # Check whether anything inside `.forgecruise/` outside `state/` is untracked
                    fc_dir = self.control_root / ".forgecruise"
                    non_state = (
                        [p for p in fc_dir.iterdir() if p.name != "state"]
                        if fc_dir.is_dir()
                        else []
                    )
                    if not non_state:
                        continue
                else:
                    continue
            dirty.append(raw_line)
        return dirty

    def sync_specs_branch(self, *, branch: str | None = None) -> ControlPlaneSyncResult:
        """Safely fast-forward pull the control-plane branch when clean and remote exists."""
        with self._lock:
            before_sha = self._head_sha()
            current_branch = self._current_branch()
            target_branch = (branch.strip() if branch and branch.strip() else None) or self.branch

            if not self._has_remote():
                return ControlPlaneSyncResult(
                    status="skipped_no_remote",
                    branch=target_branch or current_branch,
                    before_sha=before_sha,
                    after_sha=before_sha,
                    reason=f"No remote {self.remote_name!r} configured.",
                )

            if current_branch is None:
                return ControlPlaneSyncResult(
                    status="skipped_detached",
                    branch=target_branch,
                    before_sha=before_sha,
                    after_sha=before_sha,
                    reason="Control-plane repository is in detached HEAD state; skipping pull.",
                )

            effective_branch = target_branch or current_branch
            if effective_branch != current_branch:
                return ControlPlaneSyncResult(
                    status="skipped_dirty",
                    branch=current_branch,
                    before_sha=before_sha,
                    after_sha=before_sha,
                    reason=(
                        f"Checked-out branch {current_branch!r} differs from target "
                        f"{effective_branch!r}; skipping pull."
                    ),
                )

            dirty = self._dirty_entries()
            if dirty:
                return ControlPlaneSyncResult(
                    status="skipped_dirty",
                    branch=effective_branch,
                    before_sha=before_sha,
                    after_sha=before_sha,
                    reason="Control-plane working tree has uncommitted changes; skipping pull.",
                )

            ls_proc = self._run_git(
                ["ls-remote", "--heads", self.remote_name, f"refs/heads/{effective_branch}"],
                check=False,
            )
            if ls_proc.returncode != 0:
                detail = (
                    ls_proc.stderr.strip() or ls_proc.stdout.strip() or f"exit {ls_proc.returncode}"
                )
                raise HandoffError(f"Failed to query remote {self.remote_name!r}: {detail}")
            if not ls_proc.stdout.strip():
                return ControlPlaneSyncResult(
                    status="up_to_date",
                    branch=effective_branch,
                    before_sha=before_sha,
                    after_sha=before_sha,
                    reason=f"Remote branch {self.remote_name}/{effective_branch} does not exist.",
                )

            remote_ref = f"refs/remotes/{self.remote_name}/{effective_branch}"
            self._run_git(
                [
                    "fetch",
                    self.remote_name,
                    f"+refs/heads/{effective_branch}:{remote_ref}",
                ],
                check=True,
            )
            remote_sha = self._run_git(["rev-parse", remote_ref], check=True).stdout.strip()
            if before_sha == remote_sha:
                return ControlPlaneSyncResult(
                    status="up_to_date",
                    branch=effective_branch,
                    before_sha=before_sha,
                    after_sha=before_sha,
                    reason="Control-plane branch is already up to date.",
                )

            merge_proc = self._run_git(["merge", "--ff-only", remote_ref], check=False)
            if merge_proc.returncode == 0:
                after_sha = self._head_sha()
                return ControlPlaneSyncResult(
                    status="updated",
                    branch=effective_branch,
                    before_sha=before_sha,
                    after_sha=after_sha,
                    reason=f"Fast-forwarded {effective_branch} to {(after_sha or '')[:8]}.",
                )

            if before_sha is not None:
                is_ahead = self._run_git(
                    ["merge-base", "--is-ancestor", remote_sha, before_sha],
                    check=False,
                )
                if is_ahead.returncode == 0:
                    return ControlPlaneSyncResult(
                        status="up_to_date",
                        branch=effective_branch,
                        before_sha=before_sha,
                        after_sha=before_sha,
                        reason="Local control-plane branch is ahead of remote.",
                    )

            return ControlPlaneSyncResult(
                status="skipped_diverged",
                branch=effective_branch,
                before_sha=before_sha,
                after_sha=before_sha,
                reason=(
                    f"Control-plane branch {effective_branch!r} diverged from "
                    f"{self.remote_name}/{effective_branch}; skipping fast-forward."
                ),
            )

    def _collect_archive_pathspecs(self, spec_id: str, effective_specs_root: Path) -> list[str]:
        try:
            rel_specs = effective_specs_root.resolve().relative_to(self.control_root).as_posix()
        except ValueError as exc:
            raise HandoffError(
                f"specs_root {effective_specs_root} is outside control_root {self.control_root}"
            ) from exc

        pathspecs: set[str] = set()
        active_prefix = f"{rel_specs}/active/"
        archive_prefix = f"{rel_specs}/archive/"

        # Tracked files under active/ matching `<SPEC-ID>` or `<SPEC-ID>-*` (typically deleted)
        tracked_proc = self._run_git(["ls-files", "--", f"{rel_specs}/active"], check=False)
        for line in tracked_proc.stdout.splitlines():
            rel_file = line.strip()
            if not rel_file.startswith(active_prefix):
                continue
            remainder = rel_file[len(active_prefix) :]
            top_dir = remainder.split("/", 1)[0]
            if _matches_spec_dir_name(top_dir, spec_id):
                pathspecs.add(f"{active_prefix}{top_dir}")

        # Files on disk under active/ or archive/ matching `<SPEC-ID>` or `<SPEC-ID>-*`
        for bucket, prefix in (("active", active_prefix), ("archive", archive_prefix)):
            bucket_dir = effective_specs_root / bucket
            if not bucket_dir.is_dir():
                continue
            for entry in bucket_dir.iterdir():
                if _matches_spec_dir_name(entry.name, spec_id):
                    pathspecs.add(f"{prefix}{entry.name}")

        return sorted(pathspecs)

    def commit_and_push_archive(
        self,
        spec_id: str,
        *,
        message: str | None = None,
        specs_root: Path | None = None,
    ) -> ArchivePushResult:
        """Stage only `spec_id`'s active->archive relocation, commit, and push with rebase retry."""
        with self._lock:
            clean_id = spec_id.strip().upper()
            if not clean_id:
                raise HandoffError("spec_id cannot be empty")

            has_remote = self._has_remote()
            current_branch = self._current_branch()
            if self.branch is not None:
                if current_branch is None:
                    raise HandoffError(
                        f"Cannot commit archive for {clean_id}: control-plane repository is in "
                        f"detached HEAD state, expected branch {self.branch!r}."
                    )
                if current_branch != self.branch:
                    raise HandoffError(
                        f"Cannot commit archive for {clean_id}: checked-out branch "
                        f"{current_branch!r} differs from target branch {self.branch!r}."
                    )
                target_branch: str | None = self.branch
            else:
                if has_remote and current_branch is None:
                    raise HandoffError(
                        f"Cannot push archive for {clean_id}: detached HEAD and no branch "
                        "configured."
                    )
                target_branch = current_branch

            effective_specs_root = (specs_root or self.specs_root).resolve()
            pathspecs = self._collect_archive_pathspecs(clean_id, effective_specs_root)
            if not pathspecs:
                return ArchivePushResult(
                    spec_id=clean_id,
                    committed=False,
                    pushed=False,
                    reason=f"No active/archive paths found for {clean_id}.",
                )

            self._run_git(["add", "-A", "--", *pathspecs], check=True)
            staged_proc = self._run_git(
                ["diff", "--cached", "--no-renames", "--name-only", "--", *pathspecs],
                check=True,
            )
            staged_paths = sorted(
                line.strip() for line in staged_proc.stdout.splitlines() if line.strip()
            )
            if not staged_paths:
                return ArchivePushResult(
                    spec_id=clean_id,
                    committed=False,
                    pushed=False,
                    reason=f"No archive relocation changes to commit for {clean_id}.",
                )

            commit_message = (
                message.strip()
                if message and message.strip()
                else f"chore(specs): archive {clean_id}"
            )
            self._run_git(
                [
                    "-c",
                    f"user.name={self.author_name}",
                    "-c",
                    f"user.email={self.author_email}",
                    "commit",
                    "--only",
                    "-m",
                    commit_message,
                    "--",
                    *pathspecs,
                ],
                check=True,
            )
            commit_sha = self._head_sha()

            if not has_remote:
                return ArchivePushResult(
                    spec_id=clean_id,
                    committed=True,
                    pushed=False,
                    commit_sha=commit_sha,
                    staged_paths=staged_paths,
                    reason=f"Committed archive for {clean_id} locally (no remote configured).",
                )

            assert target_branch is not None
            last_error = ""
            for attempt in range(self.max_retries + 1):
                push_proc = self._run_git(
                    ["push", self.remote_name, f"HEAD:refs/heads/{target_branch}"],
                    check=False,
                )
                if push_proc.returncode == 0:
                    return ArchivePushResult(
                        spec_id=clean_id,
                        committed=True,
                        pushed=True,
                        commit_sha=self._head_sha(),
                        staged_paths=staged_paths,
                        reason=f"Committed and pushed archive for {clean_id}.",
                    )

                last_error = (
                    push_proc.stderr.strip()
                    or push_proc.stdout.strip()
                    or f"exit {push_proc.returncode}"
                )
                if attempt >= self.max_retries:
                    break

                remote_ref = f"refs/remotes/{self.remote_name}/{target_branch}"
                self._run_git(
                    [
                        "fetch",
                        self.remote_name,
                        f"+refs/heads/{target_branch}:{remote_ref}",
                    ],
                    check=True,
                )
                rebase_proc = self._run_git(
                    ["rebase", "--autostash", remote_ref],
                    check=False,
                )
                if rebase_proc.returncode != 0:
                    self._run_git(["rebase", "--abort"], check=False)
                    detail = rebase_proc.stderr.strip() or rebase_proc.stdout.strip() or last_error
                    raise HandoffError(
                        f"Rebase failed while pushing archive for {clean_id}: {detail}"
                    )

            raise HandoffError(
                f"Exhausted {self.max_retries} rebase retries pushing archive for "
                f"{clean_id}: {last_error}"
            )
