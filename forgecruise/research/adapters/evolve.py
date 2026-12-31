"""Thin Type B `OpenEvolveAdapter` & `ShinkaEvolveAdapter` with lineage & worker accounting."""

from __future__ import annotations

import errno
import hashlib
import math
import os
import stat
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import ValidationError

from forgecruise._safe_files import atomic_write_bytes_nofollow
from forgecruise.config import ResearchBackendBinding, ResearchIsolationMode
from forgecruise.research.adapters import (
    ExternalResearchAdapterBase,
    _check_non_world_writable_file,
)
from forgecruise.research.budget import BudgetExceededError, enforce_worker_parallelism_cap
from forgecruise.research.exchange import (
    DEFAULT_MAX_EVENTS_BYTES,
    DEFAULT_MAX_JSON_BYTES,
    DEFAULT_STREAM_CHUNK_BYTES,
    ExchangeError,
    ExchangeQuotaExceededError,
    ExchangeSeqConflictError,
    ExchangeValidationError,
    StagedExchangePaths,
    _assert_no_symlink_ancestors,
    _open_regular_file_nofollow_bounded,
    compute_event_seq_hash,
    parse_untrusted_json_bytes,
)
from forgecruise.research.models import (
    DIGEST_RE,
    KEY_RE,
    MAX_BUNDLE_TRIALS,
    MAX_EVIDENCE_DIGESTS,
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

DEFAULT_MAX_CHECKPOINT_HASH_BYTES = 512 * 1024 * 1024  # 512 MiB streaming raw-hash cap

_FORBIDDEN_OVERRIDE_FLAGS: frozenset[str] = frozenset(
    {
        "--override",
        "--config-override",
        "--set",
        "-o",
        "--eval-script",
        "--custom-evaluator",
        "--allow-arbitrary-config",
        "--extra-config",
        "--unsafe-eval",
        "--exec",
        "--python-eval",
    }
)

_FORBIDDEN_SCHEDULER_FLAGS: frozenset[str] = frozenset(
    {
        "--scheduler",
        "--slurm",
        "--sbatch",
        "--srun",
        "--ray",
        "--ray-address",
        "--dask",
        "--ssh",
        "--cluster",
        "--remote",
        "--remote-hosts",
        "--mpirun",
        "--mpiexec",
        "--submitit",
        "--distributed",
        "--distributed-backend",
        "--k8s",
        "--kubernetes",
        "--launcher",
    }
)

_SCHEDULER_VALUE_TOKENS: frozenset[str] = frozenset(
    {
        "slurm",
        "submitit",
        "submitit_slurm",
        "ray",
        "dask",
        "ssh",
        "cluster",
        "remote",
        "distributed",
        "mpi",
        "mpirun",
        "k8s",
        "kubernetes",
    }
)

_SCHEDULER_KEY_FLAGS: frozenset[str] = frozenset(
    {"--backend", "--executor", "--runner", "--cluster", "--launcher", "--scheduler"}
)

_WORKER_FLAG_NAMES: frozenset[str] = frozenset(
    {"--workers", "--num-workers", "--max-workers", "--parallelism", "--concurrency"}
)

_EVOLVE_STATE_MAP: dict[str, Literal["completed", "pruned", "failed", "invalid"]] = {
    "completed": "completed",
    "evaluated": "completed",
    "accepted": "completed",
    "elite": "completed",
    "kept": "completed",
    "keep": "completed",
    "ok": "completed",
    "pruned": "pruned",
    "discarded": "pruned",
    "discard": "pruned",
    "culled": "pruned",
    "rejected": "pruned",
    "failed": "failed",
    "error": "failed",
    "crashed": "failed",
    "crash": "failed",
    "timeout": "failed",
    "invalid": "invalid",
}


@dataclass(frozen=True)
class ParsedEvolveCandidate:
    """Normalized evolutionary candidate carrying island/ancestry metadata."""

    trial: ExperimentTrial
    island_id: str | None
    generation: int | None
    worker_id: str | None
    active_workers: int | None
    checkpoint_relpath: str | None


def hash_opaque_checkpoint_file(
    checkpoint_path: Path,
    *,
    root_dir: Path,
    max_bytes: int = DEFAULT_MAX_CHECKPOINT_HASH_BYTES,
) -> str:
    """Stream-hash an untrusted checkpoint file via `dir_fd` `O_NOFOLLOW` without deserializing.

    Performs descriptor-relative step-by-step traversal from `root_dir` using `O_NOFOLLOW`
    at every path component so concurrent directory swaps cannot escape `root_dir`.
    """
    return _hash_checkpoint(checkpoint_path, root_dir=root_dir, max_bytes=max_bytes)[0]


def _hash_checkpoint(checkpoint_path: Path, *, root_dir: Path, max_bytes: int) -> tuple[str, int]:
    """Return the hash and byte count from the same descriptor."""
    _assert_no_symlink_ancestors(root_dir, label="checkpoint root_dir")
    try:
        rel_path = checkpoint_path.relative_to(root_dir)
    except ValueError as exc:
        raise ExchangeValidationError(
            f"Checkpoint path escapes scratch workspace: {checkpoint_path}"
        ) from exc

    rel_posix = PurePosixPath(rel_path.as_posix())
    parts = rel_posix.parts
    if not parts or any(p in {".", "..", ""} or "/" in p or "\\" in p for p in parts):
        raise ExchangeValidationError(f"Unsafe checkpoint relative path: {checkpoint_path}")

    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        cur_fd = os.open(root_dir, dir_flags)
    except OSError as exc:
        raise ExchangeValidationError(
            f"Unable to open checkpoint root directory {root_dir}: {exc}"
        ) from exc

    file_fd = -1
    try:
        for segment in parts[:-1]:
            try:
                next_fd = os.open(segment, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                    raise ExchangeValidationError(
                        f"Symlink or non-directory forbidden in checkpoint path: {checkpoint_path}"
                    ) from exc
                raise ExchangeValidationError(
                    f"Unable to traverse checkpoint path {checkpoint_path}: {exc}"
                ) from exc
            os.close(cur_fd)
            cur_fd = next_fd

        file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            file_fd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ExchangeValidationError(
                    f"Symlink checkpoint forbidden: {checkpoint_path}"
                ) from exc
            raise ExchangeValidationError(
                f"Unable to open checkpoint {checkpoint_path}: {exc}"
            ) from exc

        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            raise ExchangeValidationError(f"Non-regular checkpoint forbidden: {checkpoint_path}")
        if st.st_nlink > 1:
            raise ExchangeValidationError(f"Hardlinked checkpoint forbidden: {checkpoint_path}")
        if st.st_size > max_bytes:
            raise ExchangeQuotaExceededError(
                f"Checkpoint size ({st.st_size}) exceeds max_bytes={max_bytes}"
            )
        hasher = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(file_fd, min(DEFAULT_STREAM_CHUNK_BYTES, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ExchangeQuotaExceededError(
                    f"Checkpoint exceeded streaming cap max_bytes={max_bytes}"
                )
            hasher.update(chunk)
        return hasher.hexdigest(), total
    finally:
        if file_fd >= 0:
            with suppress(OSError):
                os.close(file_fd)
        with suppress(OSError):
            os.close(cur_fd)


def _extract_configured_workers(binding: ResearchBackendBinding) -> int | None:
    def worker_count(value: int | float | str, label: str) -> int:
        try:
            count = int(value)
        except (OverflowError, ValueError) as exc:
            raise ResearchLaunchError(f"Invalid worker count in {label}: {value!r}") from exc
        if count < 1 or isinstance(value, bool) or (isinstance(value, float) and count != value):
            raise ResearchLaunchError(f"Invalid worker count in {label}: {value!r}")
        return count

    counts = [
        worker_count(binding.resource_limits[key], f"resource_limits.{key}")
        for key in ("max_workers", "parallelism")
        if key in binding.resource_limits
    ]
    argv = binding.fixed_argv
    for idx, token in enumerate(argv):
        flag, sep, value = token.strip().partition("=")
        if flag.lower().replace("_", "-") not in _WORKER_FLAG_NAMES:
            continue
        if not sep:
            value = argv[idx + 1] if idx + 1 < len(argv) else ""
        counts.append(worker_count(value, f"fixed_argv {flag}"))
    return max(counts, default=None)


def validate_evolve_binding(
    binding: ResearchBackendBinding,
    *,
    adapter_kind: str,
) -> tuple[str, str, int | None]:
    """Validate pinned reviewed preset, zero overrides, and zero unmanaged child schedulers."""
    preset, digest, workers, _ = _validated_evolve_inputs(binding, adapter_kind=adapter_kind)
    return preset, digest, workers


def _validated_evolve_inputs(
    binding: ResearchBackendBinding, *, adapter_kind: str
) -> tuple[str, str, int | None, bytes | None]:
    argv = list(binding.fixed_argv)
    for idx, token in enumerate(argv):
        stripped = token.strip()
        lowered = stripped.lower()
        flag_head = lowered.split("=", 1)[0].replace("_", "-")
        if flag_head in _FORBIDDEN_OVERRIDE_FLAGS or (
            lowered.startswith("-o") and not lowered.startswith("--")
        ):
            raise ResearchLaunchError(
                f"{adapter_kind} refuses arbitrary config override flag {token!r} in fixed_argv; "
                "pin a reviewed preset in local.yaml backend_bindings instead."
            )
        if flag_head in _FORBIDDEN_SCHEDULER_FLAGS:
            raise ResearchLaunchError(
                f"{adapter_kind} refuses unmanaged child scheduler flag {token!r} in fixed_argv."
            )
        # Reject Hydra override/launcher smuggling (+eval_script=..., hydra/launcher=...).
        if lowered.startswith(("+", "++", "~", "hydra/", "hydra.")):
            raise ResearchLaunchError(
                f"{adapter_kind} refuses arbitrary Hydra/override token {token!r} in fixed_argv."
            )
        if "=" in lowered and not lowered.startswith("-"):
            lhs, rhs = lowered.split("=", 1)
            if any(
                k in lhs for k in ("launcher", "scheduler", "cluster", "distributed", "remote")
            ) or any(v in rhs for v in _SCHEDULER_VALUE_TOKENS):
                raise ResearchLaunchError(
                    f"{adapter_kind} refuses unmanaged scheduler override {token!r} in fixed_argv."
                )
            raise ResearchLaunchError(
                f"{adapter_kind} refuses arbitrary key=value config override {token!r} in "
                "fixed_argv; pin all parameters inside a reviewed preset."
            )
        if flag_head in _SCHEDULER_KEY_FLAGS:
            val_part = (
                lowered.split("=", 1)[1].strip()
                if "=" in lowered
                else (argv[idx + 1].strip().lower() if idx + 1 < len(argv) else "")
            )
            if any(v in val_part for v in _SCHEDULER_VALUE_TOKENS):
                raise ResearchLaunchError(
                    f"{adapter_kind} refuses unmanaged child scheduler {token!r} ({val_part!r}) "
                    "in fixed_argv."
                )

    raw_preset = binding.resource_limits.get("preset")
    if not isinstance(raw_preset, str) or not raw_preset.strip() or ".." in Path(raw_preset).parts:
        raise ResearchLaunchError(
            f"{adapter_kind} requires a pinned reviewed preset in "
            "backend_bindings.<name>.resource_limits.preset."
        )
    preset = raw_preset.strip()

    raw_sha = binding.resource_limits.get("preset_sha256")
    if not isinstance(raw_sha, str) or not DIGEST_RE.fullmatch(raw_sha.strip()):
        raise ResearchLaunchError(
            f"{adapter_kind} requires a valid 64-hex 'preset_sha256' pin in "
            "backend_bindings.<name>.resource_limits.preset_sha256."
        )
    preset_sha = raw_sha.strip()

    preset_path = Path(preset)
    if (
        binding.isolation_mode == ResearchIsolationMode.TRUSTED_LOCAL
        and not preset_path.is_absolute()
    ):
        raise ResearchLaunchError(
            f"{adapter_kind} under trusted_local requires an absolute host path for "
            f"resource_limits.preset so its SHA-256 can be verified, got {preset!r}."
        )
    actual_bytes = None
    if preset_path.is_absolute():
        if preset_path.is_symlink() or not preset_path.is_file():
            raise ResearchLaunchError(
                f"{adapter_kind} preset file missing or symlinked: {preset_path}"
            )
        _check_non_world_writable_file(preset_path, label=f"{adapter_kind} preset")
        try:
            actual_bytes = _open_regular_file_nofollow_bounded(
                preset_path, max_bytes=DEFAULT_MAX_JSON_BYTES, reject_hardlinks=False
            )
        except (ExchangeError, OSError) as exc:
            raise ResearchLaunchError(
                f"{adapter_kind} cannot read preset {preset_path}: {exc}"
            ) from exc
        actual_sha = hashlib.sha256(actual_bytes).hexdigest()
        if actual_sha != preset_sha:
            raise ResearchLaunchError(
                f"{adapter_kind} preset digest mismatch for {preset_path}: "
                f"expected {preset_sha}, actual {actual_sha}."
            )

    configured_workers = _extract_configured_workers(binding)
    return preset, preset_sha, configured_workers, actual_bytes


def _validate_lineage_graph(
    candidates: Sequence[ParsedEvolveCandidate],
    *,
    require_parents_present: bool,
) -> None:
    """Validate acyclic lineage and reject self-parenting (plus missing parents at finalize)."""
    by_id = {c.trial.trial_id: c.trial for c in candidates}
    visiting: set[str] = set()
    visited: set[str] = set()
    for trial_id in by_id:
        if trial_id in visited:
            continue
        chain: list[str] = []
        cursor: str | None = trial_id
        while cursor is not None:
            if cursor in visiting:
                raise ExchangeValidationError(
                    f"Cyclic parent_trial_id lineage detected involving {cursor!r}"
                )
            if cursor in visited:
                break
            if cursor not in by_id:
                if require_parents_present:
                    raise ExchangeValidationError(
                        f"Trial parent_trial_id {cursor!r} references missing trial"
                    )
                break
            visiting.add(cursor)
            chain.append(cursor)
            cursor = by_id[cursor].parent_trial_id
        for node in chain:
            visiting.discard(node)
            visited.add(node)


def parse_evolve_lineage_entries(
    raw_bytes: bytes,
    *,
    adapter_prefix: str,
    metric_name: str,
    require_complete: bool = True,
    max_rows: int = MAX_BUNDLE_TRIALS,
) -> tuple[list[ParsedEvolveCandidate], int]:
    """Parse JSONL evolutionary lineage records into `ExperimentTrial` + peak workers.

    Never reads mutable checkpoint files from disk during parsing (preventing rolling-checkpoint
    seq_hash conflicts and live TOCTOU); validates acyclic lineage, strict row caps, and schema.
    """
    effective_max_rows = min(max(1, int(max_rows)), MAX_BUNDLE_TRIALS)
    if b"\x00" in raw_bytes:
        raise ExchangeValidationError("Evolutionary lineage log contains NUL bytes")
    if raw_bytes and not raw_bytes.endswith(b"\n"):
        if require_complete:
            raise ExchangeValidationError(
                "Evolutionary lineage log ends with an incomplete trailing line"
            )
        last_nl = raw_bytes.rfind(b"\n")
        raw_bytes = raw_bytes[: last_nl + 1] if last_nl >= 0 else b""

    candidates: list[ParsedEvolveCandidate] = []
    seen_ids: set[str] = set()
    distinct_workers: set[str] = set()
    reported_peak_workers = 0

    for idx, raw_line in enumerate(raw_bytes.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        if len(candidates) >= effective_max_rows:
            raise ExchangeValidationError(
                f"{adapter_prefix} lineage log exceeds hard trial cap ({effective_max_rows})."
            )
        obj = parse_untrusted_json_bytes(stripped)
        if not isinstance(obj, dict):
            raise ExchangeValidationError(f"Evolutionary lineage line {idx} must be a JSON object")

        raw_id = (
            obj.get("trial_id")
            or obj.get("candidate_id")
            or obj.get("program_id")
            or obj.get("node_id")
            or f"{adapter_prefix}-{idx:04d}"
        )
        if not isinstance(raw_id, str) or not KEY_RE.fullmatch(raw_id.strip()):
            raise ExchangeValidationError(
                f"Evolutionary lineage line {idx} has invalid trial/candidate id: {raw_id!r}"
            )
        trial_id = raw_id.strip()
        if trial_id in seen_ids:
            raise ExchangeValidationError(
                f"Evolutionary lineage line {idx} has duplicate trial_id: {trial_id!r}"
            )
        seen_ids.add(trial_id)

        raw_parent = obj.get("parent_trial_id")
        if raw_parent is None:
            raw_parent = obj.get("parent_id")
        parent_id: str | None = None
        if raw_parent is not None:
            if not isinstance(raw_parent, str) or not KEY_RE.fullmatch(raw_parent.strip()):
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} has invalid parent_id: {raw_parent!r}"
                )
            parent_id = raw_parent.strip()
            if parent_id == trial_id:
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} self-parented trial {trial_id!r}"
                )

        raw_state = str(obj.get("state") or obj.get("status") or "completed").strip().lower()
        mapped_state = _EVOLVE_STATE_MAP.get(raw_state)
        if mapped_state is None:
            raise ExchangeValidationError(
                f"Evolutionary lineage line {idx} has unrecognized state {raw_state!r}"
            )

        raw_score: Any = obj.get("claimed_score")
        if raw_score is None:
            raw_score = obj.get("score")
        if raw_score is None:
            raw_score = obj.get("fitness")
        if raw_score is None and isinstance(obj.get("metrics"), Mapping):
            raw_score = obj["metrics"].get(metric_name)
        score: float | None = None
        if raw_score is not None:
            if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} has non-numeric score {raw_score!r}"
                )
            try:
                score = float(raw_score)
            except OverflowError as exc:
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} score overflowed float64"
                ) from exc
            if not math.isfinite(score):
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} has non-finite score {raw_score!r}"
                )

        candidate_sha: str | None = None
        raw_cand_sha = obj.get("candidate_sha") or obj.get("program_sha")
        if raw_cand_sha is not None:
            if not isinstance(raw_cand_sha, str) or not DIGEST_RE.fullmatch(raw_cand_sha.strip()):
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} has invalid candidate_sha: {raw_cand_sha!r}"
                )
            candidate_sha = raw_cand_sha.strip()

        seed: int | None = None
        raw_seed = obj.get("seed")
        if raw_seed is not None:
            if isinstance(raw_seed, bool) or not isinstance(raw_seed, int):
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} has invalid seed: {raw_seed!r}"
                )
            seed = raw_seed

        scenario_ids: tuple[str, ...] = ()
        raw_scens = obj.get("scenario_ids")
        if raw_scens is not None:
            if not isinstance(raw_scens, list) or len(raw_scens) > MAX_SCENARIO_IDS:
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} scenario_ids must be a list "
                    f"(<= {MAX_SCENARIO_IDS})"
                )
            cleaned_scens: list[str] = []
            for s in raw_scens:
                if not isinstance(s, str) or not KEY_RE.fullmatch(s.strip()):
                    raise ExchangeValidationError(
                        f"Evolutionary lineage line {idx} has invalid scenario_id: {s!r}"
                    )
                cleaned_scens.append(s.strip())
            scenario_ids = tuple(cleaned_scens)

        evidence_digests: list[str] = []
        raw_digests = obj.get("evidence_digests")
        if raw_digests is not None:
            if not isinstance(raw_digests, list) or len(raw_digests) > MAX_EVIDENCE_DIGESTS:
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} evidence_digests must be a list "
                    f"(<= {MAX_EVIDENCE_DIGESTS})"
                )
            for d in raw_digests:
                if not isinstance(d, str) or not DIGEST_RE.fullmatch(d.strip()):
                    raise ExchangeValidationError(
                        f"Evolutionary lineage line {idx} has invalid digest: {d!r}"
                    )
                evidence_digests.append(d.strip())

        ckpt_rel: str | None = None
        raw_ckpt = obj.get("checkpoint_path", obj.get("checkpoint_relpath"))
        if raw_ckpt is not None:
            if not isinstance(raw_ckpt, str) or not raw_ckpt.strip():
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} has invalid checkpoint_path"
                )
            ckpt_rel = raw_ckpt.strip()
            if (
                "\\" in ckpt_rel
                or "\x00" in ckpt_rel
                or any(part in {"", ".", ".."} for part in ckpt_rel.split("/"))
            ):
                raise ExchangeValidationError(f"Unsafe checkpoint relative path: {ckpt_rel!r}")

        raw_ckpt_sha = obj.get("checkpoint_sha256")
        if raw_ckpt_sha is not None:
            if not isinstance(raw_ckpt_sha, str) or not DIGEST_RE.fullmatch(raw_ckpt_sha.strip()):
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} has invalid checkpoint_sha256"
                )
            if raw_ckpt_sha.strip() not in evidence_digests:
                if len(evidence_digests) >= MAX_EVIDENCE_DIGESTS:
                    raise ExchangeValidationError(
                        f"Evolutionary lineage line {idx} exceeds {MAX_EVIDENCE_DIGESTS} digests"
                    )
                evidence_digests.append(raw_ckpt_sha.strip())

        raw_worker = obj.get("worker_id")
        worker_id = str(raw_worker).strip() if raw_worker is not None else None
        if worker_id:
            distinct_workers.add(worker_id)

        raw_active = obj.get("active_workers")
        active_workers: int | None = None
        if raw_active is not None:
            if isinstance(raw_active, bool) or not isinstance(raw_active, int) or raw_active < 1:
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} has invalid active_workers: {raw_active!r}"
                )
            active_workers = raw_active
            reported_peak_workers = max(reported_peak_workers, active_workers)

        raw_island = obj.get("island_id")
        island_id = str(raw_island).strip() if raw_island is not None else None

        raw_gen = obj.get("generation")
        generation: int | None = None
        if raw_gen is not None:
            if isinstance(raw_gen, bool) or not isinstance(raw_gen, int) or raw_gen < 0:
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} has invalid generation: {raw_gen!r}"
                )
            generation = raw_gen

        try:
            trial = ExperimentTrial(
                trial_id=trial_id,
                parent_trial_id=parent_id,
                seq=len(candidates) + 1,
                candidate_sha=candidate_sha,
                seed=seed,
                scenario_ids=scenario_ids,
                claimed_score=score,
                state=mapped_state,
                evidence_digests=tuple(evidence_digests),
            )
        except ValidationError as exc:
            raise ExchangeValidationError(
                f"Evolutionary lineage line {idx} failed trial schema validation: {exc}"
            ) from exc

        candidates.append(
            ParsedEvolveCandidate(
                trial=trial,
                island_id=island_id,
                generation=generation,
                worker_id=worker_id,
                active_workers=active_workers,
                checkpoint_relpath=ckpt_rel,
            )
        )

    _validate_lineage_graph(candidates, require_parents_present=require_complete)
    # Worker identities can rotate between generations. They are only a
    # conservative fallback for tools that omit concurrency telemetry.
    observed_peak = reported_peak_workers or max(len(distinct_workers), 1 if candidates else 0)
    return candidates, observed_peak


class _BaseEvolveAdapter(ExternalResearchAdapterBase):
    """Shared evolutionary adapter logic for OpenEvolve and ShinkaEvolve."""

    adapter_kind: str = "evolve"
    config_filename: str = "evolve_config.json"
    lineage_filenames: tuple[str, ...] = ("lineage.jsonl", "candidates.jsonl")
    patch_filenames: tuple[str, ...] = ("best_program.patch", "best.patch", "finalist.patch")
    checkpoint_filenames: tuple[str, ...] = (
        "checkpoint.bin",
        "checkpoint.pkl",
        "checkpoint.pt",
        "checkpoint.ckpt",
        "checkpoint.state",
    )

    def _validate_before_start(
        self,
        request: ResearchRequest,
        staged: StagedExchangePaths,
    ) -> None:
        _ = staged
        if not isinstance(request.contract.task, OptimizationTask):
            raise ResearchLaunchError(
                f"{self.adapter_kind} supports Type B OptimizationTask only, "
                f"got mode={request.contract.task.mode!r}."
            )
        _preset, _preset_sha, configured_workers = validate_evolve_binding(
            self._binding, adapter_kind=self.adapter_kind
        )
        target_workers = (
            configured_workers
            if configured_workers is not None
            else int(request.effective_budget.parallelism)
        )
        try:
            enforce_worker_parallelism_cap(
                target_workers,
                attempt_budget=request.effective_budget,
                policy=self._policy if self._policy.max_budget is not None else None,
            )
        except BudgetExceededError as exc:
            raise ResearchLaunchError(str(exc)) from exc

    def _prepare_scratch(
        self,
        request: ResearchRequest,
        staged: StagedExchangePaths,
    ) -> None:
        task = request.contract.task
        assert isinstance(task, OptimizationTask)
        preset, preset_sha, configured_workers, preset_bytes = _validated_evolve_inputs(
            self._binding, adapter_kind=self.adapter_kind
        )
        if (
            self.isolation_capability == ResearchIsolationMode.ISOLATED_CONTAINER
            and preset_bytes is not None
        ):
            # Stage exactly the verified bytes without exposing the host directory.
            name = "reviewed-preset" + Path(preset).suffix
            atomic_write_bytes_nofollow(
                staged.scratch_dir / name,
                preset_bytes,
                state_dir=staged.scratch_dir,
                file_mode=0o444,
            )
            preset = f"/research/scratch/{name}"
        effective_workers = (
            min(configured_workers, int(request.effective_budget.parallelism))
            if configured_workers is not None
            else int(request.effective_budget.parallelism)
        )
        max_trials = self._trial_limit(request)
        config_payload = {
            "adapter": self.adapter_kind,
            "attempt_id": request.attempt_id,
            "spec_id": request.spec_id,
            "preset": preset,
            "preset_sha256": preset_sha,
            "metric_name": task.metric_name,
            "unit": task.unit,
            "direction": task.direction,
            "min_effect": task.min_effect,
            "evaluation_plan_sha": task.evaluation_plan_sha,
            "max_wall_seconds": request.effective_budget.wall_seconds,
            "max_trials": max_trials,
            "max_workers": effective_workers,
            "reserved_parallelism": request.effective_budget.parallelism,
            "allow_unmanaged_schedulers": False,
            "lineage_relpath": self.lineage_filenames[0],
            "best_patch_relpath": self.patch_filenames[0],
        }
        # Worker-readable config in scratch/; authoritative metadata strictly in controller state!
        self._write_scratch_json(staged.scratch_dir, self.config_filename, config_payload)
        self._write_controller_meta(
            request.attempt_id,
            {**config_payload, "bundle_materialized": False},
        )

    def _load_meta(self, record: Mapping[str, Any]) -> dict[str, Any]:
        return self._read_controller_meta(str(record["attempt_id"]))

    def _effective_worker_cap(self, meta: Mapping[str, Any]) -> int:
        reserved = int(meta.get("reserved_parallelism") or 1)
        binding_cap = int(meta.get("max_workers") or reserved)
        return max(1, min(reserved, binding_cap))

    def _find_lineage_file(self, record: Mapping[str, Any]) -> Path | None:
        scratch_dir = Path(str(record["scratch_dir"]))
        out_dir = Path(str(record["out_dir"]))
        for base in (scratch_dir, out_dir):
            for fname in self.lineage_filenames:
                candidate = base / fname
                if candidate.exists() or candidate.is_symlink():
                    return candidate
        return None

    def observed_parallelism(self, job_handle: str) -> int:
        """Return observed peak concurrent worker count charged against the shared attempt."""
        with self._lock:
            record = self._transport._read_record_by_handle(job_handle)
            observed = record.get("observed_parallelism")
            if isinstance(observed, int) and observed >= 1:
                return observed
            with suppress(ExchangeValidationError):
                meta = self._load_meta(record)
                raw_w = meta.get("max_workers")
                if isinstance(raw_w, int) and raw_w >= 1:
                    return raw_w
            return 1

    def _record_worker_peak(
        self, record: dict[str, Any], meta: Mapping[str, Any], peak: int
    ) -> int:
        previous = int(record.get("observed_parallelism") or 0)
        if peak > previous:
            self._update_transport_record_fields(
                str(record["attempt_id"]), {"observed_parallelism": peak}
            )
        observed = max(peak, previous)
        cap = self._effective_worker_cap(meta)
        if observed > cap:
            raise ExchangeValidationError(
                f"{self.adapter_kind} peak concurrent workers ({observed}) exceeded "
                f"worker parallelism cap ({cap})."
            )
        return observed

    def _translate_events(
        self,
        record: dict[str, Any],
        *,
        after_seq: int,
    ) -> Sequence[ResearchProgress | ExperimentTrial] | None:
        meta = self._load_meta(record)
        if meta.get("bundle_materialized") is True:
            return None
        lineage_path = self._find_lineage_file(record)
        if lineage_path is None:
            return ()
        max_bytes = min(
            int(record.get("max_output_bytes") or DEFAULT_MAX_JSON_BYTES),
            DEFAULT_MAX_EVENTS_BYTES,
        )
        max_trials = int(meta.get("max_trials") or MAX_BUNDLE_TRIALS)
        raw = _open_regular_file_nofollow_bounded(lineage_path, max_bytes=max_bytes)
        parsed_cands, peak_workers = parse_evolve_lineage_entries(
            raw,
            adapter_prefix=self.adapter_kind,
            metric_name=str(meta["metric_name"]),
            require_complete=False,
            max_rows=max_trials,
        )
        self._record_worker_peak(record, meta, peak_workers)
        raw_priors = record.get("prior_seq_hashes") or {}
        priors = {int(k): str(v) for k, v in raw_priors.items()}
        observed: dict[int, str] = {}
        out_events: list[ExperimentTrial] = []
        for cand in parsed_cands:
            t = cand.trial
            seq_hash = compute_event_seq_hash(t)
            if t.seq in priors and priors[t.seq] != seq_hash:
                raise ExchangeSeqConflictError(
                    f"{self.adapter_kind} lineage conflict at seq={t.seq}: "
                    f"persisted {priors[t.seq]} != observed {seq_hash}"
                )
            observed[t.seq] = seq_hash
            if t.seq > after_seq:
                out_events.append(t)
        missing_priors = sorted(seq for seq in priors if seq not in observed)
        if missing_priors:
            raise ExchangeSeqConflictError(
                f"{self.adapter_kind} lineage historical truncation at seq(s): {missing_priors}"
            )
        if observed != priors:
            self._update_transport_record_fields(
                str(record["attempt_id"]),
                {"prior_seq_hashes": {str(k): v for k, v in sorted(observed.items())}},
            )
        return tuple(out_events)

    def _collect_opaque_checkpoint_hashes(
        self,
        scratch_dir: Path,
        candidates: Sequence[ParsedEvolveCandidate],
        *,
        max_bytes: int,
    ) -> dict[str, str]:
        """Hash checkpoint files post-exit under a single count and byte budget."""
        hashes: dict[str, str] = {}
        declared = {c.checkpoint_relpath for c in candidates if c.checkpoint_relpath}
        declared.update(
            rel for rel in self.checkpoint_filenames if os.path.lexists(scratch_dir / rel)
        )
        if len(declared) > MAX_EVIDENCE_DIGESTS:
            raise ExchangeQuotaExceededError(f"Checkpoint count exceeds {MAX_EVIDENCE_DIGESTS}")
        remaining = min(max_bytes, DEFAULT_MAX_CHECKPOINT_HASH_BYTES)
        for rel in sorted(declared):
            hashes[rel], consumed = _hash_checkpoint(
                scratch_dir / rel, root_dir=scratch_dir, max_bytes=remaining
            )
            remaining -= consumed
        return hashes

    def _materialize_out_bundle(self, record: dict[str, Any]) -> None:
        out_dir = Path(str(record["out_dir"]))
        scratch_dir = Path(str(record["scratch_dir"]))
        meta = self._load_meta(record)
        if meta.get("bundle_materialized") is True:
            return

        blobs_dir = self._prepare_output(out_dir, meta)

        lineage_path = self._find_lineage_file(record)
        if lineage_path is None:
            raise ExchangeValidationError(f"{self.adapter_kind} did not produce a lineage log.")
        max_bytes = min(
            int(record.get("max_output_bytes") or DEFAULT_MAX_JSON_BYTES),
            DEFAULT_MAX_EVENTS_BYTES,
        )
        max_trials = int(meta.get("max_trials") or MAX_BUNDLE_TRIALS)
        raw_lineage = _open_regular_file_nofollow_bounded(lineage_path, max_bytes=max_bytes)
        candidates, peak_workers = parse_evolve_lineage_entries(
            raw_lineage,
            adapter_prefix=self.adapter_kind,
            metric_name=str(meta["metric_name"]),
            require_complete=True,
            max_rows=max_trials,
        )
        if not candidates:
            raise ExchangeValidationError(f"{self.adapter_kind} lineage log contains zero trials.")

        effective_observed = self._record_worker_peak(record, meta, peak_workers)

        trials = tuple(c.trial for c in candidates)
        events_bytes = b"".join(canonical_json_bytes(t) + b"\n" for t in trials)
        journal_sha = hashlib.sha256(events_bytes).hexdigest()

        artifacts: list[ResearchArtifact] = []

        # Export best program diff as content-addressed blob.
        patch_bytes = b""
        for patch_name in self.patch_filenames:
            candidate_patch = scratch_dir / patch_name
            if candidate_patch.exists() or candidate_patch.is_symlink():
                patch_bytes = _open_regular_file_nofollow_bounded(
                    candidate_patch,
                    max_bytes=int(record.get("max_output_bytes") or DEFAULT_MAX_JSON_BYTES),
                )
                break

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

        # Hash checkpoints strictly POST-EXIT via dir_fd O_NOFOLLOW (never deserialized).
        opaque_checkpoints = self._collect_opaque_checkpoint_hashes(
            scratch_dir, candidates, max_bytes=int(record["max_output_bytes"])
        )

        completed_cands = [
            c
            for c in candidates
            if c.trial.state == "completed" and c.trial.claimed_score is not None
        ]
        direction = str(meta["direction"])
        best_cand: ParsedEvolveCandidate | None = None
        if completed_cands:
            best_cand = (
                min(completed_cands, key=lambda c: float(c.trial.claimed_score or 0.0))
                if direction == "minimize"
                else max(completed_cands, key=lambda c: float(c.trial.claimed_score or 0.0))
            )

        report_lines = [
            f"# {self.adapter_kind} Evolutionary Summary: {meta['spec_id']} ({meta['attempt_id']})",
            "",
            f"- **Reviewed Preset**: `{meta['preset']}` (sha256=`{meta['preset_sha256']}`)",
            f"- **Metric**: `{meta['metric_name']}` ({direction}, unit=`{meta['unit']}`)",
            f"- **Concurrent Workers**: peak={effective_observed} / "
            f"cap={self._effective_worker_cap(meta)}",
            f"- **Trials**: total={len(trials)}, completed={len(completed_cands)}",
            f"- **Best Candidate**: "
            f"{best_cand.trial.trial_id if best_cand else 'none'} "
            f"(score={best_cand.trial.claimed_score if best_cand else 'n/a'})",
            f"- **Finalist Patch SHA-256**: `{finalist_patch_sha or 'none'}`",
        ]
        if opaque_checkpoints:
            report_lines.append("- **Opaque Checkpoints (hashed only, never deserialized)**:")
            for ckpt_name, ckpt_sha in sorted(opaque_checkpoints.items()):
                report_lines.append(f"  - `{ckpt_name}`: `{ckpt_sha}`")
        report_lines.extend(
            [
                "",
                "| Seq | Trial | Parent | Island | Gen | Worker | State | Score |",
                "|---:|---|---|---|---:|---|---|---:|",
            ]
        )
        for cand in candidates:
            t = cand.trial
            score_s = f"{t.claimed_score:.6g}" if t.claimed_score is not None else "-"
            gen_s = str(cand.generation) if cand.generation is not None else "-"
            report_lines.append(
                f"| {t.seq} | {t.trial_id} | {t.parent_trial_id or '-'} | "
                f"{cand.island_id or '-'} | {gen_s} | {cand.worker_id or '-'} | "
                f"{t.state} | {score_s} |"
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
        self._publish_bundle(out_dir, meta, events_bytes, bundle)


class OpenEvolveAdapter(_BaseEvolveAdapter):
    """Thin `openevolve-run.py` reviewed-preset adapter with island lineage & worker accounting."""

    adapter_kind: str = "openevolve"
    config_filename: str = "openevolve_config.json"
    lineage_filenames: tuple[str, ...] = (
        "openevolve_lineage.jsonl",
        "lineage.jsonl",
        "candidates.jsonl",
    )


class ShinkaEvolveAdapter(_BaseEvolveAdapter):
    """Thin `shinka_launch` reviewed-preset adapter with archive lineage & worker accounting."""

    adapter_kind: str = "shinkaevolve"
    config_filename: str = "shinka_launch_config.json"
    lineage_filenames: tuple[str, ...] = (
        "shinka_lineage.jsonl",
        "lineage.jsonl",
        "candidates.jsonl",
    )
