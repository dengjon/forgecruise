"""Shared admission gate and verified initial-checkout consumer for seeded delivery Specs."""

from __future__ import annotations

import hashlib
import re
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from forgecruise._safe_files import atomic_write_bytes_nofollow, ensure_private_dir
from forgecruise.research.models import DIGEST_RE, ResearchSeedBinding

if TYPE_CHECKING:
    from forgecruise.models import PathBoundaryCheck, SpecContract
    from forgecruise.ports import WorkspaceSandbox
    from forgecruise.specs import FilesystemSpecStore
    from forgecruise.store import RuntimeStore
    from forgecruise.workspace import GitWorktreeSandbox

MAX_SEED_PATCH_BYTES = 16 * 1024 * 1024  # 16 MiB defensive cap
MAX_SPIKE_EVIDENCE_BYTES = 4 * 1024 * 1024  # 4 MiB defensive cap
_SAFE_STEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class ResearchSeedError(RuntimeError):
    """Fail-closed error raised during clean-seed verification or initial-checkout import."""

    def __init__(
        self,
        message: str,
        *,
        boundary_check: PathBoundaryCheck | None = None,
    ) -> None:
        super().__init__(message)
        self.boundary_check = boundary_check


@dataclass(frozen=True)
class SeedConsumeResult:
    """Outcome of clean-seed consumption during `prepare_coding_execution`."""

    applied: bool
    already_applied: bool
    seed_commit_sha: str
    base_oid: str


def _safe_attempt_dir_name(attempt_id: str) -> str:
    cleaned = attempt_id.strip()
    if not cleaned or not _SAFE_STEM_RE.fullmatch(cleaned):
        raise ResearchSeedError(f"Unsafe research attempt_id for sealed storage: {attempt_id!r}")
    return cleaned


def _validate_digest(digest: str, *, label: str) -> str:
    cleaned = digest.strip().lower()
    if not DIGEST_RE.fullmatch(cleaned):
        raise ResearchSeedError(f"Invalid {label} digest: {digest!r}")
    return cleaned


def canonical_sealed_blob_path(state_dir: Path, *, attempt_id: str, blob_sha: str) -> Path:
    """Return canonical controller-owned immutable sealed blob path under `state_dir`."""
    safe_attempt = _safe_attempt_dir_name(attempt_id)
    clean_sha = _validate_digest(blob_sha, label="seed_patch_sha")
    return state_dir / "research" / "sealed" / safe_attempt / "blobs" / clean_sha


def _candidate_sealed_blob_paths(
    state_dir: Path, *, attempt_id: str, blob_sha: str
) -> tuple[Path, ...]:
    safe_attempt = _safe_attempt_dir_name(attempt_id)
    clean_sha = _validate_digest(blob_sha, label="seed_patch_sha")
    return (
        state_dir / "research" / "sealed" / safe_attempt / "blobs" / clean_sha,
        state_dir / "research" / "adapters" / "sealed" / safe_attempt / "blobs" / clean_sha,
    )


def persist_verified_seed_blob(
    state_dir: Path,
    *,
    attempt_id: str,
    seed_patch_sha: str,
    patch_bytes: bytes,
) -> Path:
    """Persist a verified finalist patch blob into immutable controller storage (`O_NOFOLLOW`)."""
    clean_sha = _validate_digest(seed_patch_sha, label="seed_patch_sha")
    actual_sha = hashlib.sha256(patch_bytes).hexdigest()
    if actual_sha != clean_sha:
        raise ResearchSeedError(
            f"Refusing to persist tampered seed patch blob for {attempt_id!r}: "
            f"expected {clean_sha}, got {actual_sha}."
        )
    target = canonical_sealed_blob_path(state_dir, attempt_id=attempt_id, blob_sha=clean_sha)
    from forgecruise.research.exchange import _assert_no_symlink_ancestors

    _assert_no_symlink_ancestors(target.parent, label="sealed research blob directory")
    ensure_private_dir(state_dir / "research", mode=0o700)
    ensure_private_dir(state_dir / "research" / "sealed", mode=0o700)
    ensure_private_dir(target.parent.parent, mode=0o700)
    ensure_private_dir(target.parent, mode=0o700)
    atomic_write_bytes_nofollow(
        target,
        patch_bytes,
        state_dir=target.parent,
        file_mode=0o600,
        sync_dir=True,
    )
    return target


def read_verified_seed_blob(
    state_dir: Path,
    *,
    attempt_id: str,
    seed_patch_sha: str,
    max_bytes: int = MAX_SEED_PATCH_BYTES,
) -> bytes:
    """Resolve & SHA-256-verify `seed_patch_sha` exclusively from controller sealed storage."""
    from forgecruise.research.exchange import (
        ExchangeError,
        _assert_no_symlink_ancestors,
        _open_regular_file_nofollow_bounded,
    )

    clean_sha = _validate_digest(seed_patch_sha, label="seed_patch_sha")
    candidates = _candidate_sealed_blob_paths(state_dir, attempt_id=attempt_id, blob_sha=clean_sha)
    last_err: str | None = None
    for candidate in candidates:
        try:
            _assert_no_symlink_ancestors(candidate, label="sealed seed blob")
        except ExchangeError as exc:
            raise ResearchSeedError(
                f"Unsafe sealed seed blob path for {attempt_id!r}: {exc}"
            ) from exc
        if not candidate.exists():
            continue
        try:
            raw_bytes = _open_regular_file_nofollow_bounded(
                candidate,
                max_bytes=max_bytes,
                reject_hardlinks=True,
            )
        except (ExchangeError, FileNotFoundError) as exc:
            last_err = str(exc)
            raise ResearchSeedError(
                f"Unable to read sealed seed patch blob {clean_sha[:12]} for {attempt_id!r}: {exc}"
            ) from exc
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != clean_sha:
            raise ResearchSeedError(
                f"Tampered sealed seed patch blob for {attempt_id!r}: "
                f"expected SHA-256 {clean_sha}, got {actual_sha}."
            )
        return raw_bytes

    detail = f" ({last_err})" if last_err else ""
    raise ResearchSeedError(
        f"Sealed seed patch blob {clean_sha[:12]} not found in controller immutable storage "
        f"for attempt {attempt_id!r}{detail}."
    )


def is_seeded_spec_admissible(
    spec: SpecContract,
    store: RuntimeStore,
    *,
    project_id: str,
) -> bool:
    """Return whether a delivery Spec with `seed_binding` may enter autonomous dispatch.

    Admits a seeded delivery Spec ONLY when:
    1. `spec` is a non-SPIKE, non-promotion delivery Spec with non-empty `allowed_paths`,
       `spec_review is True`, `spec_approved is True`, and matching `provenance_from`.
    2. `RuntimeStore` holds an exact `status == "applied"` `PROMOTE` decision + applied
       outbox reservation matching `(project_id, reserved_spec_id == spec.id, source_spec_id,
       source_attempt_id, audit_sha, base_oid, seed_patch_sha, evidence_sha)` along with
       complete 0-Lessons evidence audit report digests (`auditor_report_sha` &
       `skeptic_report_sha`).
    """
    binding = spec.seed_binding
    if not isinstance(binding, ResearchSeedBinding):
        return False
    from forgecruise.models import SpecKind

    if spec.kind == SpecKind.SPIKE or spec.is_promotion:
        return False
    if not spec.allowed_paths:
        return False
    if not (spec.spec_review is True and spec.spec_approved is True):
        return False
    if spec.provenance_from != binding.source_spec_id:
        return False

    clean_project = project_id.strip()
    if not clean_project:
        return False

    record = store.find_applied_promote_seed_binding(
        project_id=clean_project,
        reserved_spec_id=spec.id,
    )
    if record is None:
        return False

    return (
        record.get("project_id") == clean_project
        and record.get("reserved_spec_id") == spec.id
        and record.get("decision_status") == "applied"
        and record.get("decision_action") == "PROMOTE"
        and record.get("spec_outbox_status") == "applied"
        and record.get("evidence_outbox_status") == "applied"
        and record.get("source_spec_id") == binding.source_spec_id
        and record.get("source_attempt_id") == binding.source_attempt_id
        and record.get("audit_sha") == binding.audit_sha
        and record.get("base_oid") == binding.base_oid
        and record.get("seed_patch_sha") == binding.seed_patch_sha
        and record.get("evidence_sha") == binding.evidence_sha
        and record.get("evidence_outbox_digest") == binding.evidence_sha
        and bool(record.get("auditor_report_sha"))
        and bool(record.get("skeptic_report_sha"))
    )


def resolve_companion_evidence_path(
    spec: SpecContract,
    spec_store: FilesystemSpecStore,
) -> Path:
    """Resolve `spike-evidence.md` sibling beside `spec.md` without following symlinks."""
    if spec.file_path:
        raw_fp = Path(spec.file_path)
        if raw_fp.is_absolute():
            return raw_fp.parent / "spike-evidence.md"
        if spec_store.repo_root is not None:
            candidate = spec_store.repo_root / raw_fp
            if candidate.parent.exists():
                return candidate.parent / "spike-evidence.md"
    return spec_store._canonical_spec_file_for(spec).parent / "spike-evidence.md"


def verify_companion_spike_evidence(
    spec: SpecContract,
    spec_store: FilesystemSpecStore,
    *,
    expected_evidence_sha: str,
) -> Path:
    """Read companion `spike-evidence.md` via `O_NOFOLLOW` and verify SHA-256."""
    from forgecruise.research.exchange import (
        ExchangeError,
        _assert_no_symlink_ancestors,
        _open_regular_file_nofollow_bounded,
    )

    clean_sha = _validate_digest(expected_evidence_sha, label="evidence_sha")
    evidence_path = resolve_companion_evidence_path(spec, spec_store)
    try:
        _assert_no_symlink_ancestors(evidence_path, label="spike-evidence.md")
        raw_bytes = _open_regular_file_nofollow_bounded(
            evidence_path,
            max_bytes=MAX_SPIKE_EVIDENCE_BYTES,
            reject_hardlinks=False,
        )
    except (ExchangeError, FileNotFoundError, OSError) as exc:
        raise ResearchSeedError(
            f"Missing or unsafe companion spike-evidence.md for {spec.id}: {exc}"
        ) from exc
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if actual_sha != clean_sha:
        raise ResearchSeedError(
            f"Companion spike-evidence.md digest mismatch for {spec.id}: "
            f"expected {clean_sha}, got {actual_sha}."
        )
    return evidence_path


def _build_seed_commit_message(binding: ResearchSeedBinding) -> str:
    return (
        f"chore(research): import verified seed from {binding.source_spec_id}\n\n"
        f"ForgeCruise-Seed-Spec: {binding.source_spec_id}\n"
        f"ForgeCruise-Seed-Attempt: {binding.source_attempt_id}\n"
        f"ForgeCruise-Seed-Audit-SHA: {binding.audit_sha}\n"
        f"ForgeCruise-Seed-Patch-SHA: {binding.seed_patch_sha}\n"
        f"ForgeCruise-Seed-Evidence-SHA: {binding.evidence_sha}\n"
    )


def evaluate_seed_patch_readonly(
    sandbox: GitWorktreeSandbox,
    *,
    base_oid: str,
    spec: SpecContract,
    patch_bytes: bytes,
) -> tuple[PathBoundaryCheck | None, str | None, str | None]:
    """Validate `git apply --check`, resulting tree OID, and zero-waiver hard boundaries.

    Executes strictly inside an ephemeral temporary Git repository borrowing objects
    read-only via `objects/info/alternates`, performing ZERO writes to `sandbox.repo_root`,
    `.git/worktrees`, or `verify_scratch_root` (safe during non-mutating `preview` and
    concurrent daemon operation).
    """
    from forgecruise.config import BoundaryPolicyConfig
    from forgecruise.models import AllowedPathsMode, TestIntegrityMode
    from forgecruise.research.audit import _apply_patch_hardened
    from forgecruise.workspace import GitWorktreeSandbox, WorkspaceError, _run_git_hardened

    git_bin = sandbox.git_bin
    try:
        common_proc = _run_git_hardened(
            ["--no-optional-locks", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=sandbox.repo_root,
            git_bin=git_bin,
            check=True,
        )
        common_dir = Path(common_proc.stdout.strip())
        objects_dir = common_dir / "objects"
        if not objects_dir.is_dir():
            return None, f"Repository object directory unavailable: {objects_dir}", None

        type_proc = _run_git_hardened(
            ["--no-optional-locks", "cat-file", "-t", base_oid],
            cwd=sandbox.repo_root,
            git_bin=git_bin,
            check=False,
        )
        if type_proc.returncode != 0 or type_proc.stdout.strip() != "commit":
            return None, f"Pinned base_oid {base_oid!r} is not a valid commit in repository", None

        fmt_proc = _run_git_hardened(
            ["--no-optional-locks", "rev-parse", "--show-object-format"],
            cwd=sandbox.repo_root,
            git_bin=git_bin,
            check=False,
        )
        obj_format = fmt_proc.stdout.strip() if fmt_proc.returncode == 0 else ""

        strict_policy = BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.HARD,
            test_integrity_mode=TestIntegrityMode.HARD,
            test_paths=list(sandbox.boundary_policy.test_paths),
            verification_control_paths=list(sandbox.boundary_policy.verification_control_paths),
            max_files_warning=sandbox.boundary_policy.max_files_warning,
            max_lines_warning=sandbox.boundary_policy.max_lines_warning,
        )
        zero_waiver_spec = spec.model_copy(update={"authorized_protected_paths": []})

        with tempfile.TemporaryDirectory(prefix="fc-seed-ro-") as tmp_root_str:
            tmp_root = Path(tmp_root_str)
            tmp_repo = tmp_root / "repo"
            tmp_repo.mkdir(mode=0o700)
            init_args = ["init", "-q"]
            if obj_format in {"sha1", "sha256"}:
                init_args.append(f"--object-format={obj_format}")
            _run_git_hardened(init_args, cwd=tmp_repo, git_bin=git_bin, check=True)

            alt_file = tmp_repo / ".git" / "objects" / "info" / "alternates"
            alt_file.parent.mkdir(parents=True, exist_ok=True)
            alt_file.write_text(f"{objects_dir}\n", encoding="utf-8")

            _run_git_hardened(
                ["checkout", "--detach", "--quiet", base_oid],
                cwd=tmp_repo,
                git_bin=git_bin,
                check=True,
            )
            apply_err = _apply_patch_hardened(tmp_repo, patch_bytes, git_bin=git_bin)
            if apply_err is not None:
                return None, apply_err, None

            tree_proc = _run_git_hardened(
                ["write-tree"],
                cwd=tmp_repo,
                git_bin=git_bin,
                check=True,
            )
            resulting_tree_oid = tree_proc.stdout.strip().lower()

            strict_sandbox = GitWorktreeSandbox(
                tmp_repo,
                protected_paths=list(sandbox.protected_paths),
                boundary_policy=strict_policy,
                worktrees_root=tmp_root / "worktrees",
                state_dir=tmp_root / "state",
                verify_scratch_root=tmp_root / "scratch",
                git_bin=git_bin,
            )
            boundary_check = strict_sandbox.check_path_boundaries(
                tmp_repo,
                base_oid,
                zero_waiver_spec,
                grant=None,
                require_non_empty_allowed_paths=True,
            )
            return boundary_check, None, resulting_tree_oid
    except (WorkspaceError, OSError) as exc:
        return None, f"Read-only seed evaluation failed: {exc}", None


def _commit_matches_verified_seed(
    worktree_path: Path,
    commit_sha: str,
    *,
    binding: ResearchSeedBinding,
    expected_tree_oid: str,
    git_bin: str,
) -> bool:
    """Verify `commit_sha` has parent == `base_oid`, exact full-line trailers, and exact tree."""
    from forgecruise.workspace import _run_git_hardened

    parent_proc = _run_git_hardened(
        ["rev-list", "--parents", "-n", "1", commit_sha],
        cwd=worktree_path,
        git_bin=git_bin,
        check=False,
    )
    if parent_proc.returncode != 0:
        return False
    parts = parent_proc.stdout.strip().split()
    if len(parts) != 2 or parts[1].lower() != binding.base_oid.lower():
        return False

    tree_proc = _run_git_hardened(
        ["rev-parse", f"{commit_sha}^{{tree}}"],
        cwd=worktree_path,
        git_bin=git_bin,
        check=False,
    )
    if tree_proc.returncode != 0 or tree_proc.stdout.strip().lower() != expected_tree_oid.lower():
        return False

    msg_proc = _run_git_hardened(
        ["show", "-s", "--format=%B", commit_sha],
        cwd=worktree_path,
        git_bin=git_bin,
        check=False,
    )
    if msg_proc.returncode != 0:
        return False
    body_lines = {line.strip() for line in msg_proc.stdout.splitlines()}
    required_lines = (
        f"ForgeCruise-Seed-Spec: {binding.source_spec_id}",
        f"ForgeCruise-Seed-Attempt: {binding.source_attempt_id}",
        f"ForgeCruise-Seed-Audit-SHA: {binding.audit_sha}",
        f"ForgeCruise-Seed-Patch-SHA: {binding.seed_patch_sha}",
        f"ForgeCruise-Seed-Evidence-SHA: {binding.evidence_sha}",
    )
    return all(line in body_lines for line in required_lines)


def _reset_worktree_hard(worktree_path: Path, *, git_bin: str) -> None:
    from forgecruise.workspace import _run_git_hardened

    with suppress(Exception):
        _run_git_hardened(
            ["reset", "--hard", "HEAD"],
            cwd=worktree_path,
            git_bin=git_bin,
            check=False,
        )
        _run_git_hardened(
            ["clean", "-fd"],
            cwd=worktree_path,
            git_bin=git_bin,
            check=False,
        )


def _check_hard_seed_boundary(
    sandbox: WorkspaceSandbox,
    *,
    worktree_path: Path,
    base_sha: str,
    spec: SpecContract,
) -> PathBoundaryCheck:
    """Enforce zero-waiver hard path and test-integrity boundaries on imported seed files."""
    from forgecruise.config import BoundaryPolicyConfig
    from forgecruise.models import AllowedPathsMode, TestIntegrityMode
    from forgecruise.workspace import GitWorktreeSandbox

    zero_waiver_spec = spec.model_copy(update={"authorized_protected_paths": []})
    if isinstance(sandbox, GitWorktreeSandbox):
        strict_policy = BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.HARD,
            test_integrity_mode=TestIntegrityMode.HARD,
            test_paths=list(sandbox.boundary_policy.test_paths),
            verification_control_paths=list(sandbox.boundary_policy.verification_control_paths),
            max_files_warning=sandbox.boundary_policy.max_files_warning,
            max_lines_warning=sandbox.boundary_policy.max_lines_warning,
        )
        strict_sandbox = GitWorktreeSandbox(
            sandbox.repo_root,
            protected_paths=list(sandbox.protected_paths),
            boundary_policy=strict_policy,
            worktrees_root=sandbox.worktrees_root,
            state_dir=sandbox.state_dir,
            verify_scratch_root=sandbox.verify_scratch_root,
            git_bin=sandbox.git_bin,
            submodules=sandbox.submodules,
            submodule_mirrors=sandbox.submodule_mirrors,
            repo_locks=sandbox.repo_locks,
        )
        return strict_sandbox.check_path_boundaries(
            worktree_path,
            base_sha,
            zero_waiver_spec,
            grant=None,
            require_non_empty_allowed_paths=True,
        )
    return sandbox.check_path_boundaries(worktree_path, base_sha, zero_waiver_spec, grant=None)


def consume_verified_research_seed(
    *,
    spec: SpecContract,
    store: RuntimeStore,
    spec_store: FilesystemSpecStore,
    sandbox: WorkspaceSandbox,
    worktree_path: Path,
    base_sha: str,
    project_id: str,
    state_dir: Path,
    require_existing: bool = False,
    handoff_head: str | None = None,
) -> SeedConsumeResult:
    """Verify and apply an approved research seed patch EXACTLY ONCE onto a fresh checkout.

    Preserves `base_sha` (`== seed_binding.base_oid`) as the original full-diff review base so
    Independent Review inspects every imported seed line plus subsequent hardening edits.
    """
    binding = spec.seed_binding
    if not isinstance(binding, ResearchSeedBinding):
        raise ResearchSeedError(f"Spec {spec.id} does not declare a seed_binding.")

    # 1. Re-verify shared admission predicate fail-closed at checkout time.
    if not is_seeded_spec_admissible(spec, store, project_id=project_id):
        raise ResearchSeedError(
            f"Seeded delivery Spec {spec.id} failed admission check against applied PROMOTE "
            f"reservation for {binding.source_spec_id} ({binding.source_attempt_id})."
        )

    # 2. Verify companion `spike-evidence.md` digest via O_NOFOLLOW.
    verify_companion_spike_evidence(
        spec,
        spec_store,
        expected_evidence_sha=binding.evidence_sha,
    )

    # 3. Verify pinned `base_oid` matches target branch base with zero base drift BEFORE git ops.
    if base_sha.lower() != binding.base_oid.lower():
        raise ResearchSeedError(
            f"Base drift detected for seeded Spec {spec.id}: target branch is at {base_sha}, "
            f"but seed_binding pins base_oid {binding.base_oid}. Refusing fuzzy patch apply."
        )

    git_bin = getattr(sandbox, "git_bin", "git")

    from forgecruise.research.audit import _apply_patch_hardened
    from forgecruise.workspace import GitWorktreeSandbox, WorkspaceError, _run_git_hardened

    # 4. Resolve & re-verify immutable seed patch bytes exclusively from controller storage.
    patch_bytes = read_verified_seed_blob(
        state_dir,
        attempt_id=binding.source_attempt_id,
        seed_patch_sha=binding.seed_patch_sha,
    )

    # 5. Inspect commits on the delivery branch since `base_sha` (hooks disabled).
    try:
        rev_proc = _run_git_hardened(
            ["rev-list", "--reverse", f"{base_sha}..{handoff_head or 'HEAD'}"],
            cwd=worktree_path,
            git_bin=git_bin,
            check=True,
        )
    except WorkspaceError as exc:
        raise ResearchSeedError(
            f"Unable to inspect delivery branch lineage for seeded Spec {spec.id}: {exc}"
        ) from exc

    branch_commits = [line.strip() for line in rev_proc.stdout.splitlines() if line.strip()]
    if branch_commits:
        first_commit = branch_commits[0]
        if not isinstance(sandbox, GitWorktreeSandbox):
            raise ResearchSeedError(
                f"Cannot verify existing seed commit tree on {spec.id} without GitWorktreeSandbox."
            )
        seed_bc, seed_apply_err, expected_tree_oid = evaluate_seed_patch_readonly(
            sandbox,
            base_oid=binding.base_oid,
            spec=spec,
            patch_bytes=patch_bytes,
        )
        if seed_apply_err is not None or expected_tree_oid is None:
            raise ResearchSeedError(
                f"Sealed seed verification failed for existing branch on {spec.id}: "
                f"{seed_apply_err or 'missing expected tree OID'}"
            )
        if seed_bc is None or not seed_bc.passed:
            detail = seed_bc.reason if seed_bc is not None else "missing boundary check"
            raise ResearchSeedError(
                f"Sealed seed failed hard boundary check on existing branch "
                f"for {spec.id}: {detail}",
                boundary_check=seed_bc,
            )
        if not _commit_matches_verified_seed(
            worktree_path,
            first_commit,
            binding=binding,
            expected_tree_oid=expected_tree_oid,
            git_bin=git_bin,
        ):
            raise ResearchSeedError(
                f"Existing branch commits on {spec.id} do not start with verified seed commit "
                f"matching sealed tree for {binding.source_spec_id} "
                f"({binding.seed_patch_sha[:12]})."
            )
        # Verified seed already committed with exact matching tree — NEVER double-apply!
        return SeedConsumeResult(
            applied=False,
            already_applied=True,
            seed_commit_sha=first_commit,
            base_oid=base_sha,
        )

    if require_existing or handoff_head is not None:
        raise ResearchSeedError(f"Missing verified seed commit for {spec.id} handoff.")

    # An empty base..HEAD also includes older ancestors. Never apply or roll back
    # over a different checkout or pre-existing changes.
    try:
        head = _run_git_hardened(
            ["rev-parse", "--verify", "HEAD"],
            cwd=worktree_path,
            git_bin=git_bin,
            check=True,
        ).stdout.strip()
        if head.lower() != base_sha.lower():
            raise ResearchSeedError(
                f"Base drift for {spec.id}: checkout HEAD {head} differs from {base_sha}."
            )
        status = _run_git_hardened(
            [
                "--no-optional-locks",
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--ignore-submodules=none",
            ],
            cwd=worktree_path,
            git_bin=git_bin,
            check=True,
        )
        if status.stdout:
            raise ResearchSeedError(f"Seed import for {spec.id} requires a clean worktree.")
    except WorkspaceError as exc:
        raise ResearchSeedError(f"Unable to verify fresh checkout for {spec.id}: {exc}") from exc

    # 6. Apply cleanly with hooks disabled, verify boundaries, and commit before coding.
    apply_err = _apply_patch_hardened(worktree_path, patch_bytes, git_bin=git_bin)
    if apply_err is not None:
        _reset_worktree_hard(worktree_path, git_bin=git_bin)
        raise ResearchSeedError(f"Clean-seed patch application failed for {spec.id}: {apply_err}")

    boundary_check = _check_hard_seed_boundary(
        sandbox,
        worktree_path=worktree_path,
        base_sha=base_sha,
        spec=spec,
    )
    if not boundary_check.passed:
        _reset_worktree_hard(worktree_path, git_bin=git_bin)
        raise ResearchSeedError(
            f"Clean-seed import failed hard boundary check for {spec.id}: {boundary_check.reason}",
            boundary_check=boundary_check,
        )

    try:
        seed_commit_sha = sandbox.commit_all(
            worktree_path,
            _build_seed_commit_message(binding),
        )
    except WorkspaceError as exc:
        _reset_worktree_hard(worktree_path, git_bin=git_bin)
        raise ResearchSeedError(
            f"Failed to commit verified research seed for {spec.id}: {exc}"
        ) from exc

    return SeedConsumeResult(
        applied=True,
        already_applied=False,
        seed_commit_sha=seed_commit_sha,
        base_oid=base_sha,
    )


__all__ = [
    "MAX_SEED_PATCH_BYTES",
    "MAX_SPIKE_EVIDENCE_BYTES",
    "ResearchSeedError",
    "SeedConsumeResult",
    "canonical_sealed_blob_path",
    "consume_verified_research_seed",
    "evaluate_seed_patch_readonly",
    "is_seeded_spec_admissible",
    "persist_verified_seed_blob",
    "read_verified_seed_blob",
    "resolve_companion_evidence_path",
    "verify_companion_spike_evidence",
]
