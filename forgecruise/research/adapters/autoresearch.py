"""Thin Type B `AutoresearchAdapter` (`karpathy/autoresearch` git-ratchet + `results.tsv`)."""

from __future__ import annotations

import errno
import hashlib
import math
import os
import re
import shutil
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from forgecruise._safe_files import atomic_write_bytes_nofollow
from forgecruise.config import ResearchBackendBinding
from forgecruise.research.adapters import ExternalResearchAdapterBase
from forgecruise.research.exchange import (
    DEFAULT_MAX_EVENTS_BYTES,
    DEFAULT_MAX_JSON_BYTES,
    DEFAULT_MAX_WALK_DEPTH,
    ExchangeSeqConflictError,
    ExchangeValidationError,
    StagedExchangePaths,
    _assert_no_symlink_ancestors,
    _open_regular_file_nofollow_bounded,
    compute_event_seq_hash,
)
from forgecruise.research.models import (
    DIGEST_RE,
    GIT_OID_RE,
    KEY_RE,
    MAX_BUNDLE_TRIALS,
    MAX_SCENARIO_IDS,
    ExperimentTrial,
    OptimizationTask,
    ResearchArtifact,
    ResearchArtifactBundle,
    ResearchProgress,
    ResearchRequest,
    canonical_json_bytes,
)
from forgecruise.research.process import ResearchLaunchError
from forgecruise.workspace import (
    WorkspaceError,
    _assert_dir_symlinks_contained,
    _make_scratch_tree_writable,
    _run_git_hardened,
)

DEFAULT_AUTORESEARCH_MAX_TRIALS = 256
DEFAULT_AUTORESEARCH_MAX_WALL_SECONDS = 24 * 3600

_SHORT_OR_FULL_OID_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_MAX_GIT_META_ENTRIES = 8192

_FORBIDDEN_GIT_CONFIG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?im)^\s*\[\s*remote\b"),
    re.compile(r"(?im)^\s*\[\s*include(?:if)?\b"),
    re.compile(r"(?im)^\s*\[\s*diff\b"),
    re.compile(r"(?im)^\s*\[\s*filter\b"),
    re.compile(r"(?im)^\s*\[\s*credential\b"),
    re.compile(r"(?im)^\s*\[\s*submodule\b"),
    re.compile(r"(?im)^\s*\[\s*url\b"),
    re.compile(
        r"(?im)^\s*(?:path|worktree|gitdir|hookspath|fsmonitor|sshcommand|external|textconv)\s*="
    ),
)

_FORBIDDEN_UNBOUNDED_FLAGS: frozenset[str] = frozenset(
    {
        "--infinite",
        "--forever",
        "--overnight",
        "--no-time-limit",
        "--no-trial-limit",
        "--unlimited",
        "--unbounded",
        "--loop-forever",
    }
)

_ZERO_BOUND_FLAG_NAMES: frozenset[str] = frozenset(
    {
        "--max-trials",
        "--trials",
        "--wall-seconds",
        "--max-wall-seconds",
        "--timeout",
        "--time-limit",
    }
)

_STATUS_MAP: dict[str, Literal["completed", "pruned", "failed", "invalid"]] = {
    "keep": "completed",
    "kept": "completed",
    "completed": "completed",
    "ok": "completed",
    "improved": "completed",
    "baseline": "completed",
    "discard": "pruned",
    "discarded": "pruned",
    "pruned": "pruned",
    "revert": "pruned",
    "reverted": "pruned",
    "crash": "failed",
    "crashed": "failed",
    "error": "failed",
    "failed": "failed",
    "timeout": "failed",
    "oom": "failed",
    "invalid": "invalid",
}

_KEPT_RAW_STATUSES: frozenset[str] = frozenset(
    {"keep", "kept", "completed", "ok", "improved", "baseline"}
)


@dataclass(frozen=True)
class ParsedAutoresearchRow:
    """Single translated row from `results.tsv` preserving ratchet commit & outcome."""

    trial: ExperimentTrial
    commit: str | None
    raw_status: str
    description: str


def validate_autoresearch_binding(binding: ResearchBackendBinding) -> None:
    """Reject indefinite overnight/unbounded CLI flags in `fixed_argv` fail-closed."""
    argv = list(binding.fixed_argv)
    for idx, token in enumerate(argv):
        lowered = token.strip().lower()
        if lowered in _FORBIDDEN_UNBOUNDED_FLAGS:
            raise ResearchLaunchError(
                f"AutoresearchAdapter refuses unbounded/overnight flag {token!r} in fixed_argv."
            )
        for prefix in _ZERO_BOUND_FLAG_NAMES:
            if lowered.startswith(f"{prefix}="):
                raw_val = lowered.split("=", 1)[1].strip()
                if raw_val in {"0", "-1", "none", "inf", "infinity", "unlimited"}:
                    raise ResearchLaunchError(
                        f"AutoresearchAdapter refuses unbounded limit {token!r} in fixed_argv."
                    )
            elif lowered == prefix and idx + 1 < len(argv):
                next_val = argv[idx + 1].strip().lower()
                if next_val in {"0", "-1", "none", "inf", "infinity", "unlimited"}:
                    raise ResearchLaunchError(
                        f"AutoresearchAdapter refuses unbounded limit '{token} {argv[idx + 1]}' "
                        "in fixed_argv."
                    )


def compile_autoresearch_program_md(
    request: ResearchRequest,
    *,
    max_trials: int,
    base_program_md: str = "",
) -> str:
    """Compile a `ResearchContract` into a bounded `karpathy/autoresearch`-style `program.md`."""
    task = request.contract.task
    if not isinstance(task, OptimizationTask):
        raise ResearchLaunchError(
            f"AutoresearchAdapter requires Type B OptimizationTask, got mode={task.mode!r}."
        )
    lines = [
        f"# Autoresearch Program: {request.spec_id} ({request.attempt_id})",
        "",
        f"- **Question**: {request.contract.question}",
        f"- **Metric**: `{task.metric_name}` ({task.direction}, unit=`{task.unit}`, "
        f"min_effect=`{task.min_effect}`)",
        f"- **Evaluation Plan Commitment**: `{task.evaluation_plan_sha}`",
        f"- **Hard Wall-Clock Cap**: `{request.effective_budget.wall_seconds}` seconds",
        f"- **Hard Trial Cap**: `{max_trials}` trials (strictly bounded; never run indefinitely)",
        "- **Workspace**: Operate strictly inside the disconnected scratch Git repo (`repo/`). "
        "Record every trial (including kept, discarded, and crashed runs) in `results.tsv`.",
        "",
        "## Fixed Harness Contract",
        "- Read-only inputs live in `$FORGECRUISE_RESEARCH_IN_DIR` (`program.md`, "
        "`public_plan.json`, `request.json`, `snapshot/`).",
        "- Never modify the fixed evaluation harness or read host paths outside the exchange.",
        "",
    ]
    if base_program_md.strip():
        lines.extend(["## Spec Program Context", base_program_md.strip(), ""])
    return "\n".join(lines)


def _parse_finite_score(raw: str, *, line_no: int) -> float | None:
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in {"-", "na", "n/a", "none", "null"}:
        return None
    try:
        val = float(cleaned)
    except (ValueError, OverflowError) as exc:
        raise ExchangeValidationError(
            f"results.tsv line {line_no} has non-numeric score {raw!r}"
        ) from exc
    if not math.isfinite(val):
        raise ExchangeValidationError(f"results.tsv line {line_no} has non-finite score {raw!r}")
    return val


def parse_autoresearch_results_tsv(
    raw_bytes: bytes,
    *,
    metric_name: str,
    require_complete: bool = True,
    max_rows: int = MAX_BUNDLE_TRIALS,
) -> list[ParsedAutoresearchRow]:
    """Deterministically translate `results.tsv` into ordered `ExperimentTrial` records.

    Preserves kept (`completed`), discarded (`pruned`), crashed (`failed`), and
    `invalid` trials along the git-ratchet ancestry chain while enforcing a strict
    upper bound on parsed row count (`max_rows <= MAX_BUNDLE_TRIALS`).
    """
    effective_max_rows = min(max(1, int(max_rows)), MAX_BUNDLE_TRIALS)
    if b"\x00" in raw_bytes:
        raise ExchangeValidationError("results.tsv contains NUL bytes")
    try:
        text = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ExchangeValidationError(f"results.tsv is not valid UTF-8: {exc}") from exc

    if raw_bytes and not raw_bytes.endswith(b"\n"):
        if require_complete:
            raise ExchangeValidationError(
                "results.tsv ends with an incomplete (non-newline-terminated) trailing line"
            )
        last_nl = text.rfind("\n")
        text = text[: last_nl + 1] if last_nl >= 0 else ""

    raw_lines = [line for line in text.splitlines() if line.strip()]
    if not raw_lines:
        return []

    header = [col.strip().lower() for col in raw_lines[0].split("\t")]
    if len(header) < 2 or "status" not in header:
        raise ExchangeValidationError(
            "results.tsv header must be tab-separated and include at least 'status' "
            f"and a metric/score column, got {raw_lines[0]!r}"
        )
    if len(set(header)) != len(header):
        raise ExchangeValidationError(f"results.tsv header has duplicate columns: {header!r}")

    metric_candidates = (
        metric_name.strip().lower(),
        "score",
        "claimed_score",
        "val_bpb",
        "metric",
        "value",
    )
    score_col: str | None = None
    for cand in metric_candidates:
        if cand in header:
            score_col = cand
            break
    if score_col is None:
        raise ExchangeValidationError(
            f"results.tsv header missing score column for metric {metric_name!r}: {header!r}"
        )

    data_lines = raw_lines[1:]
    if len(data_lines) > effective_max_rows:
        raise ExchangeValidationError(
            f"Autoresearch results.tsv has {len(data_lines)} trials, exceeding hard trial cap "
            f"({effective_max_rows})."
        )

    rows: list[ParsedAutoresearchRow] = []
    seen_trial_ids: set[str] = set()
    latest_kept_trial_id: str | None = None

    for row_idx, raw_line in enumerate(data_lines, start=1):
        line_no = row_idx + 1
        fields = raw_line.split("\t")
        if len(fields) != len(header):
            raise ExchangeValidationError(
                f"results.tsv line {line_no} has {len(fields)} column(s), expected {len(header)}"
            )
        row_map = dict(zip(header, (f.strip() for f in fields), strict=True))

        raw_status = row_map["status"].lower()
        mapped_state = _STATUS_MAP.get(raw_status)
        if mapped_state is None:
            raise ExchangeValidationError(
                f"results.tsv line {line_no} has unrecognized status {row_map['status']!r}"
            )

        score = _parse_finite_score(row_map[score_col], line_no=line_no)
        if mapped_state == "completed" and score is None:
            raise ExchangeValidationError(
                f"results.tsv line {line_no} marks trial kept/completed without a finite score"
            )

        raw_tid = row_map.get("trial_id") or f"ar-{row_idx:04d}"
        if not KEY_RE.fullmatch(raw_tid):
            raise ExchangeValidationError(
                f"results.tsv line {line_no} has invalid trial_id {raw_tid!r}"
            )
        if raw_tid in seen_trial_ids:
            raise ExchangeValidationError(
                f"results.tsv line {line_no} has duplicate trial_id {raw_tid!r}"
            )
        seen_trial_ids.add(raw_tid)

        explicit_parent = row_map.get("parent_trial_id") or None
        if explicit_parent is not None:
            if not KEY_RE.fullmatch(explicit_parent):
                raise ExchangeValidationError(
                    f"results.tsv line {line_no} has invalid parent_trial_id {explicit_parent!r}"
                )
            if explicit_parent == raw_tid:
                raise ExchangeValidationError(
                    f"results.tsv line {line_no} self-parented trial {raw_tid!r}"
                )
        parent_id = explicit_parent if explicit_parent is not None else latest_kept_trial_id

        raw_commit = row_map.get("commit") or None
        raw_cand_sha = row_map.get("candidate_sha") or None
        candidate_sha: str | None = None
        if raw_cand_sha:
            if not DIGEST_RE.fullmatch(raw_cand_sha):
                raise ExchangeValidationError(
                    f"results.tsv line {line_no} has invalid candidate_sha {raw_cand_sha!r}"
                )
            candidate_sha = raw_cand_sha
        elif raw_commit and DIGEST_RE.fullmatch(raw_commit):
            candidate_sha = raw_commit

        seed: int | None = None
        raw_seed = row_map.get("seed")
        if raw_seed:
            try:
                seed = int(raw_seed)
            except ValueError as exc:
                raise ExchangeValidationError(
                    f"results.tsv line {line_no} has invalid seed {raw_seed!r}"
                ) from exc

        scenario_ids: tuple[str, ...] = ()
        raw_scenarios = row_map.get("scenario_ids")
        if raw_scenarios:
            parts = [s.strip() for s in raw_scenarios.split(",") if s.strip()]
            if len(parts) > MAX_SCENARIO_IDS:
                raise ExchangeValidationError(
                    f"results.tsv line {line_no} exceeds {MAX_SCENARIO_IDS} scenario_ids"
                )
            for scen in parts:
                if not KEY_RE.fullmatch(scen):
                    raise ExchangeValidationError(
                        f"results.tsv line {line_no} has invalid scenario_id {scen!r}"
                    )
            scenario_ids = tuple(parts)

        try:
            trial = ExperimentTrial(
                trial_id=raw_tid,
                parent_trial_id=parent_id,
                seq=row_idx,
                candidate_sha=candidate_sha,
                seed=seed,
                scenario_ids=scenario_ids,
                claimed_score=score,
                state=mapped_state,
            )
        except ValidationError as exc:
            raise ExchangeValidationError(
                f"results.tsv line {line_no} failed trial schema validation: {exc}"
            ) from exc

        rows.append(
            ParsedAutoresearchRow(
                trial=trial,
                commit=raw_commit,
                raw_status=raw_status,
                description=row_map.get("description", ""),
            )
        )
        if raw_status in _KEPT_RAW_STATUSES:
            latest_kept_trial_id = raw_tid

    return rows


def _copy_snapshot_tree_no_symlinks(src: Path, dst: Path) -> None:
    """Copy read-only snapshot files into disposable scratch repo without `.git` or escapes."""
    if dst.exists() or dst.is_symlink():
        if dst.is_symlink():
            raise ResearchLaunchError(f"Refusing symlinked scratch repo path: {dst}")
        _make_scratch_tree_writable(dst)
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)
    _assert_dir_symlinks_contained(src, container_root=src, rel_label="snapshot")
    for root_str, dirnames, filenames in os.walk(src, followlinks=False):
        root_p = Path(root_str)
        rel_root = root_p.relative_to(src)
        dirnames[:] = [d for d in sorted(dirnames) if d.casefold() != ".git"]
        target_root = dst / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for dirname in dirnames:
            src_sub = root_p / dirname
            if src_sub.is_symlink():
                raise ResearchLaunchError(f"Symlink directory forbidden in snapshot: {src_sub}")
            (target_root / dirname).mkdir(parents=True, exist_ok=True)
        for fname in sorted(filenames):
            if fname.casefold() == ".git":
                continue
            src_file = root_p / fname
            if src_file.is_symlink():
                raise ResearchLaunchError(f"Symlink file forbidden in snapshot: {src_file}")
            dst_file = target_root / fname
            shutil.copy2(src_file, dst_file)
            os.chmod(dst_file, 0o755 if os.access(src_file, os.X_OK) else 0o644)


def _walk_git_dir_verify_contained(git_dir: Path) -> None:
    """Descriptor-relative O_NOFOLLOW walk of `.git` rejecting symlinks, links, and redirects."""
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        root_fd = os.open(git_dir, dir_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ExchangeValidationError(f"Symlinked .git directory forbidden: {git_dir}") from exc
        raise ExchangeValidationError(f"Unable to open scratch .git directory: {exc}") from exc

    forbidden_top_entries = frozenset({"commondir", "gitdir", "worktrees", "modules"})
    forbidden_rel_entries = frozenset(
        {"objects/info/alternates", "objects/info/http-alternates", "info/grafts"}
    )
    entry_count = 0

    def _walk(dir_fd: int, prefix: str, depth: int) -> None:
        nonlocal entry_count
        if depth > DEFAULT_MAX_WALK_DEPTH:
            raise ExchangeValidationError(
                f"Scratch .git directory nesting exceeded {DEFAULT_MAX_WALK_DEPTH}"
            )
        with os.scandir(dir_fd) as entries:
            names = sorted(e.name for e in entries)
        for name in names:
            entry_count += 1
            if entry_count > _MAX_GIT_META_ENTRIES:
                raise ExchangeValidationError("Scratch .git entry count exceeded safe cap")
            rel = f"{prefix}/{name}" if prefix else name
            if (not prefix and name in forbidden_top_entries) or rel in forbidden_rel_entries:
                raise ExchangeValidationError(
                    f"Scratch Git repository contains forbidden redirect entry '.git/{rel}'"
                )
            st = os.lstat(name, dir_fd=dir_fd)
            if stat.S_ISLNK(st.st_mode):
                raise ExchangeValidationError(
                    f"Symlink forbidden inside scratch .git directory: '.git/{rel}'"
                )
            if stat.S_ISDIR(st.st_mode):
                try:
                    child_fd = os.open(name, dir_flags, dir_fd=dir_fd)
                except OSError as exc:
                    raise ExchangeValidationError(
                        f"Unable to open scratch .git subdirectory '.git/{rel}': {exc}"
                    ) from exc
                try:
                    _walk(child_fd, rel, depth + 1)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(st.st_mode):
                if st.st_nlink > 1:
                    raise ExchangeValidationError(
                        f"Hardlinked file forbidden inside scratch .git directory: '.git/{rel}'"
                    )
                if prefix == "hooks" and not name.endswith(".sample"):
                    raise ExchangeValidationError(
                        f"Custom Git hook forbidden inside scratch repo: '.git/{rel}'"
                    )
            else:
                raise ExchangeValidationError(
                    f"Non-regular file forbidden inside scratch .git directory: '.git/{rel}'"
                )

    try:
        _walk(root_fd, "", 0)
    finally:
        os.close(root_fd)

    # Validate .git/config strictly BEFORE invoking any host git subprocess on repo_dir.
    cfg_path = git_dir / "config"
    if cfg_path.exists() or cfg_path.is_symlink():
        raw_cfg = _open_regular_file_nofollow_bounded(cfg_path, max_bytes=256 * 1024)
        try:
            cfg_text = raw_cfg.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ExchangeValidationError(f"Scratch .git/config is not valid UTF-8: {exc}") from exc
        for pattern in _FORBIDDEN_GIT_CONFIG_PATTERNS:
            if pattern.search(cfg_text):
                raise ExchangeValidationError(
                    "Scratch .git/config contains forbidden external/remote/hook/diff directive."
                )


def _assert_scratch_repo_disconnected(repo_dir: Path, *, git_bin: str = "git") -> None:
    """Verify scratch Git repo is physically disconnected (no redirects, symlinks, or remotes)."""
    _assert_no_symlink_ancestors(repo_dir, label="autoresearch scratch repo")
    git_dir = repo_dir / ".git"
    if git_dir.is_symlink() or not git_dir.is_dir():
        raise ExchangeValidationError(
            f"Autoresearch scratch repository missing private .git directory: {repo_dir}"
        )
    _walk_git_dir_verify_contained(git_dir)
    try:
        remotes = _run_git_hardened(
            ["remote"],
            cwd=repo_dir,
            git_bin=git_bin,
            check=True,
        ).stdout.strip()
    except WorkspaceError as exc:
        raise ExchangeValidationError(
            f"Unable to verify disconnected autoresearch scratch repo: {exc}"
        ) from exc
    if remotes:
        raise ExchangeValidationError(
            f"Autoresearch scratch repository must remain disconnected (found remotes: {remotes!r})"
        )


class AutoresearchAdapter(ExternalResearchAdapterBase):
    """Thin Type B `karpathy/autoresearch` adapter over isolated file-exchange transport."""

    adapter_kind: str = "autoresearch"

    def _resolve_max_trials(self, request: ResearchRequest) -> int:
        if request.effective_budget.trials > 0:
            return min(int(request.effective_budget.trials), MAX_BUNDLE_TRIALS)
        if self._policy.max_budget is not None and self._policy.max_budget.trials > 0:
            return min(int(self._policy.max_budget.trials), MAX_BUNDLE_TRIALS)
        return min(DEFAULT_AUTORESEARCH_MAX_TRIALS, MAX_BUNDLE_TRIALS)

    def _validate_before_start(
        self,
        request: ResearchRequest,
        staged: StagedExchangePaths,
    ) -> None:
        _ = staged
        if not isinstance(request.contract.task, OptimizationTask):
            raise ResearchLaunchError(
                "AutoresearchAdapter supports Type B OptimizationTask only, "
                f"got mode={request.contract.task.mode!r}."
            )
        validate_autoresearch_binding(self._binding)
        if request.effective_budget.wall_seconds > DEFAULT_AUTORESEARCH_MAX_WALL_SECONDS:
            raise ResearchLaunchError(
                f"AutoresearchAdapter wall_seconds ({request.effective_budget.wall_seconds}) "
                f"exceeds hard ceiling ({DEFAULT_AUTORESEARCH_MAX_WALL_SECONDS}s)."
            )

    def _prepare_scratch(
        self,
        request: ResearchRequest,
        staged: StagedExchangePaths,
    ) -> None:
        task = request.contract.task
        assert isinstance(task, OptimizationTask)
        max_trials = self._resolve_max_trials(request)

        repo_dir = staged.scratch_dir / "repo"
        _copy_snapshot_tree_no_symlinks(staged.snapshot_dir, repo_dir)

        try:
            _run_git_hardened(["init", "-b", "autoresearch-scratch"], cwd=repo_dir, check=True)
            _run_git_hardened(
                ["config", "user.name", "ForgeCruise Autoresearch"], cwd=repo_dir, check=True
            )
            _run_git_hardened(
                ["config", "user.email", "autoresearch@forgecruise.local"], cwd=repo_dir, check=True
            )
            _run_git_hardened(["config", "commit.gpgsign", "false"], cwd=repo_dir, check=True)
            _run_git_hardened(["add", "-A"], cwd=repo_dir, check=True)
            _run_git_hardened(
                ["commit", "--allow-empty", "-m", "baseline snapshot"], cwd=repo_dir, check=True
            )
            baseline_oid = _run_git_hardened(
                ["rev-parse", "HEAD"], cwd=repo_dir, check=True
            ).stdout.strip()
        except WorkspaceError as exc:
            raise ResearchLaunchError(
                f"Failed to initialize disconnected autoresearch scratch repo: {exc}"
            ) from exc

        if not GIT_OID_RE.fullmatch(baseline_oid):
            raise ResearchLaunchError(f"Invalid scratch baseline commit OID: {baseline_oid!r}")
        _assert_scratch_repo_disconnected(repo_dir)

        base_program = ""
        if staged.program_path.is_file():
            base_program = _open_regular_file_nofollow_bounded(
                staged.program_path, max_bytes=DEFAULT_MAX_JSON_BYTES, reject_hardlinks=False
            ).decode("utf-8", errors="replace")
        compiled_program = compile_autoresearch_program_md(
            request,
            max_trials=max_trials,
            base_program_md=base_program,
        )
        atomic_write_bytes_nofollow(
            staged.scratch_dir / "program.md",
            compiled_program.encode("utf-8"),
            state_dir=staged.scratch_dir,
            file_mode=0o600,
            sync_dir=True,
        )
        config_payload = {
            "adapter": self.adapter_kind,
            "attempt_id": request.attempt_id,
            "spec_id": request.spec_id,
            "metric_name": task.metric_name,
            "unit": task.unit,
            "direction": task.direction,
            "min_effect": task.min_effect,
            "evaluation_plan_sha": task.evaluation_plan_sha,
            "max_wall_seconds": request.effective_budget.wall_seconds,
            "max_trials": max_trials,
            "baseline_commit": baseline_oid,
            "repo_relpath": "repo",
            "results_tsv_relpath": "results.tsv",
        }
        # Worker-readable copy in scratch/; authoritative copy lives ONLY in controller state.
        self._write_scratch_json(staged.scratch_dir, "autoresearch_config.json", config_payload)
        self._write_controller_meta(
            request.attempt_id,
            {**config_payload, "bundle_materialized": False},
        )

    def _find_results_tsv(self, record: Mapping[str, Any]) -> tuple[Path | None, bool]:
        scratch_tsv = Path(str(record["scratch_dir"])) / "results.tsv"
        if scratch_tsv.exists() or scratch_tsv.is_symlink():
            return scratch_tsv, False
        out_tsv = Path(str(record["out_dir"])) / "results.tsv"
        if out_tsv.exists() or out_tsv.is_symlink():
            return out_tsv, True
        return None, False

    def _load_meta(self, record: Mapping[str, Any]) -> dict[str, Any]:
        return self._read_controller_meta(str(record["attempt_id"]))

    def _translate_events(
        self,
        record: dict[str, Any],
        *,
        after_seq: int,
    ) -> Sequence[ResearchProgress | ExperimentTrial] | None:
        meta = self._load_meta(record)
        if meta.get("bundle_materialized") is True:
            return None
        tsv_path, _in_out = self._find_results_tsv(record)
        if tsv_path is None:
            return ()
        max_bytes = min(
            int(record.get("max_output_bytes") or DEFAULT_MAX_JSON_BYTES),
            DEFAULT_MAX_EVENTS_BYTES,
        )
        max_trials = int(meta["max_trials"])
        raw = _open_regular_file_nofollow_bounded(tsv_path, max_bytes=max_bytes)
        parsed_rows = parse_autoresearch_results_tsv(
            raw,
            metric_name=str(meta["metric_name"]),
            require_complete=False,
            max_rows=max_trials,
        )
        raw_priors = record.get("prior_seq_hashes") or {}
        priors = {int(k): str(v) for k, v in raw_priors.items()}
        observed: dict[int, str] = {}
        out_events: list[ExperimentTrial] = []
        for row in parsed_rows:
            trial = row.trial
            seq_hash = compute_event_seq_hash(trial)
            if trial.seq in priors and priors[trial.seq] != seq_hash:
                raise ExchangeSeqConflictError(
                    f"Autoresearch results.tsv conflict at seq={trial.seq}: "
                    f"persisted {priors[trial.seq]} != observed {seq_hash}"
                )
            observed[trial.seq] = seq_hash
            if trial.seq > after_seq:
                out_events.append(trial)
        missing_priors = sorted(seq for seq in priors if seq not in observed)
        if missing_priors:
            raise ExchangeSeqConflictError(
                f"Autoresearch results.tsv historical truncation at seq(s): {missing_priors}"
            )
        if observed != priors:
            self._update_transport_record_fields(
                str(record["attempt_id"]),
                {"prior_seq_hashes": {str(k): v for k, v in sorted(observed.items())}},
            )
        return tuple(out_events)

    def _select_winner_commit(
        self,
        rows: Sequence[ParsedAutoresearchRow],
        *,
        direction: str,
        baseline_commit: str,
        repo_dir: Path,
    ) -> tuple[ParsedAutoresearchRow | None, str]:
        kept_rows = [
            r for r in rows if r.trial.state == "completed" and r.trial.claimed_score is not None
        ]
        if not kept_rows:
            # Never fall through to scratch HEAD when zero trials were kept.
            return None, baseline_commit
        winner = (
            min(kept_rows, key=lambda r: float(r.trial.claimed_score or 0.0))
            if direction == "minimize"
            else max(kept_rows, key=lambda r: float(r.trial.claimed_score or 0.0))
        )
        if winner.commit is not None:
            if not _SHORT_OR_FULL_OID_RE.fullmatch(winner.commit):
                raise ExchangeValidationError(
                    f"Winning autoresearch trial {winner.trial.trial_id!r} has invalid commit "
                    f"reference {winner.commit!r}"
                )
            verify = _run_git_hardened(
                ["rev-parse", "--verify", "--quiet", f"{winner.commit}^{{commit}}"],
                cwd=repo_dir,
                check=False,
            )
            resolved_oid = verify.stdout.strip()
            if verify.returncode != 0 or not GIT_OID_RE.fullmatch(resolved_oid):
                raise ExchangeValidationError(
                    f"Winning autoresearch commit {winner.commit!r} not found in scratch repo"
                )
            return winner, resolved_oid
        head_oid = _run_git_hardened(["rev-parse", "HEAD"], cwd=repo_dir, check=True).stdout.strip()
        if not GIT_OID_RE.fullmatch(head_oid):
            raise ExchangeValidationError(f"Invalid scratch HEAD OID: {head_oid!r}")
        return winner, head_oid

    def _materialize_out_bundle(self, record: dict[str, Any]) -> None:
        out_dir = Path(str(record["out_dir"]))
        scratch_dir = Path(str(record["scratch_dir"]))
        repo_dir = scratch_dir / "repo"

        meta = self._load_meta(record)
        _assert_scratch_repo_disconnected(repo_dir)
        if meta.get("bundle_materialized") is True:
            return

        if (out_dir / "bundle.json").exists() or (out_dir / "bundle.json").is_symlink():
            raise ExchangeValidationError(
                "Autoresearch worker must not pre-create controller-owned out/bundle.json."
            )
        if (out_dir / "events.jsonl").exists() or (out_dir / "events.jsonl").is_symlink():
            raise ExchangeValidationError(
                "Autoresearch worker must not pre-create controller-owned out/events.jsonl."
            )

        baseline_commit = str(meta["baseline_commit"])
        if not GIT_OID_RE.fullmatch(baseline_commit):
            raise ExchangeValidationError(
                f"Invalid controller baseline_commit OID: {baseline_commit!r}"
            )

        tsv_path, tsv_in_out = self._find_results_tsv(record)
        if tsv_path is None:
            raise ExchangeValidationError("Autoresearch run did not produce results.tsv.")
        max_bytes = min(
            int(record.get("max_output_bytes") or DEFAULT_MAX_JSON_BYTES),
            DEFAULT_MAX_EVENTS_BYTES,
        )
        max_trials = int(meta["max_trials"])
        raw_tsv = _open_regular_file_nofollow_bounded(tsv_path, max_bytes=max_bytes)
        parsed_rows = parse_autoresearch_results_tsv(
            raw_tsv,
            metric_name=str(meta["metric_name"]),
            require_complete=True,
            max_rows=max_trials,
        )
        if not parsed_rows:
            raise ExchangeValidationError("Autoresearch results.tsv contains zero trials.")

        trials = tuple(row.trial for row in parsed_rows)
        events_bytes = b"".join(canonical_json_bytes(t) + b"\n" for t in trials)
        journal_sha = hashlib.sha256(events_bytes).hexdigest()
        atomic_write_bytes_nofollow(
            out_dir / "events.jsonl",
            events_bytes,
            state_dir=out_dir,
            file_mode=0o600,
            sync_dir=True,
        )

        blobs_dir = out_dir / "blobs"
        blobs_dir.mkdir(parents=True, exist_ok=True)
        artifacts: list[ResearchArtifact] = []

        if tsv_in_out:
            tsv_sha = hashlib.sha256(raw_tsv).hexdigest()
            artifacts.append(
                ResearchArtifact(
                    path="results.tsv",
                    sha256=tsv_sha,
                    size_bytes=len(raw_tsv),
                    media_type="text/tab-separated-values",
                    role="metric",
                )
            )

        direction = str(meta["direction"])
        winner_row, winner_ref = self._select_winner_commit(
            parsed_rows,
            direction=direction,
            baseline_commit=baseline_commit,
            repo_dir=repo_dir,
        )

        patch_bytes = b""
        explicit_patch = scratch_dir / "finalist.patch"
        if winner_row is not None and (explicit_patch.exists() or explicit_patch.is_symlink()):
            patch_bytes = _open_regular_file_nofollow_bounded(
                explicit_patch,
                max_bytes=int(record.get("max_output_bytes") or DEFAULT_MAX_JSON_BYTES),
            )
        elif winner_row is not None and winner_ref != baseline_commit:
            try:
                diff_proc = _run_git_hardened(
                    [
                        "diff",
                        "--no-ext-diff",
                        "--no-textconv",
                        "--binary",
                        "--full-index",
                        baseline_commit,
                        winner_ref,
                        "--",
                    ],
                    cwd=repo_dir,
                    check=True,
                )
                patch_bytes = diff_proc.stdout.encode("utf-8")
            except WorkspaceError as exc:
                raise ExchangeValidationError(
                    f"Failed to export winning autoresearch diff: {exc}"
                ) from exc

        finalist_patch_sha: str | None = None
        if patch_bytes.strip():
            finalist_patch_sha = hashlib.sha256(patch_bytes).hexdigest()
            atomic_write_bytes_nofollow(
                blobs_dir / finalist_patch_sha,
                patch_bytes,
                state_dir=out_dir,
                file_mode=0o600,
                sync_dir=True,
            )
            artifacts.append(
                ResearchArtifact(
                    path=f"blobs/{finalist_patch_sha}",
                    sha256=finalist_patch_sha,
                    size_bytes=len(patch_bytes),
                    media_type="text/x-diff",
                    role="patch",
                )
            )

        kept_count = sum(1 for t in trials if t.state == "completed")
        pruned_count = sum(1 for t in trials if t.state == "pruned")
        failed_count = sum(1 for t in trials if t.state == "failed")
        winner_desc = (
            f"{winner_row.trial.trial_id} (score={winner_row.trial.claimed_score})"
            if winner_row is not None
            else "none"
        )
        report_lines = [
            f"# Autoresearch Summary: {meta['spec_id']} ({meta['attempt_id']})",
            "",
            f"- **Metric**: `{meta['metric_name']}` ({direction}, unit=`{meta['unit']}`)",
            f"- **Trials**: total={len(trials)}, kept={kept_count}, "
            f"discarded={pruned_count}, crashed={failed_count}",
            f"- **Winner**: {winner_desc}",
            f"- **Finalist Patch SHA-256**: `{finalist_patch_sha or 'none'}`",
            "",
            "| Seq | Trial | Parent | State | Score | Status | Description |",
            "|---:|---|---|---|---|---|---|",
        ]
        for row in parsed_rows:
            t = row.trial
            score_str = f"{t.claimed_score:.6g}" if t.claimed_score is not None else "-"
            desc_clean = row.description.replace("|", "\\|").replace("\n", " ")[:120]
            report_lines.append(
                f"| {t.seq} | {t.trial_id} | {t.parent_trial_id or '-'} | {t.state} | "
                f"{score_str} | {row.raw_status} | {desc_clean} |"
            )
        report_bytes = ("\n".join(report_lines) + "\n").encode("utf-8")
        report_sha = hashlib.sha256(report_bytes).hexdigest()
        atomic_write_bytes_nofollow(
            blobs_dir / report_sha,
            report_bytes,
            state_dir=out_dir,
            file_mode=0o600,
            sync_dir=True,
        )
        artifacts.append(
            ResearchArtifact(
                path=f"blobs/{report_sha}",
                sha256=report_sha,
                size_bytes=len(report_bytes),
                media_type="text/markdown",
                role="report",
            )
        )

        bundle = ResearchArtifactBundle(
            request_sha=str(record["request_sha"]),
            journal_sha=journal_sha,
            final_seq=len(trials),
            files=tuple(artifacts),
            trials=trials,
            report_sha=report_sha,
            finalist_patch_sha=finalist_patch_sha,
        )
        atomic_write_bytes_nofollow(
            out_dir / "bundle.json",
            canonical_json_bytes(bundle),
            state_dir=out_dir,
            file_mode=0o600,
            sync_dir=True,
        )
        meta["bundle_materialized"] = True
        self._write_controller_meta(str(record["attempt_id"]), meta)
