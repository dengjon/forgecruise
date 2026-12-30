"""Thin Type B `OpenEvolveAdapter` & `ShinkaEvolveAdapter` with lineage & worker accounting."""

from __future__ import annotations

import hashlib
import math
import os
import stat
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from forgecruise._safe_files import atomic_write_bytes_nofollow, read_json_nofollow
from forgecruise.config import ResearchBackendBinding, ResearchIsolationMode
from forgecruise.research.adapters import (
    ExternalResearchAdapterBase,
    _check_non_world_writable_file,
)
from forgecruise.research.budget import BudgetExceededError, enforce_worker_parallelism_cap
from forgecruise.research.exchange import (
    DEFAULT_MAX_JSON_BYTES,
    DEFAULT_STREAM_CHUNK_BYTES,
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
    }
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
    """Stream-hash an untrusted checkpoint file as opaque bytes without EVER deserializing it.

    Enforces `O_NOFOLLOW`, regular-file-only, containment inside `root_dir`, and a byte cap.
    """
    _assert_no_symlink_ancestors(checkpoint_path, label="evolve checkpoint")
    resolved_root = root_dir.resolve(strict=True)
    if checkpoint_path.is_symlink():
        raise ExchangeValidationError(f"Symlink checkpoint forbidden: {checkpoint_path}")
    real_path = checkpoint_path.resolve(strict=True)
    if not real_path.is_relative_to(resolved_root):
        raise ExchangeValidationError(
            f"Checkpoint path escapes scratch workspace: {checkpoint_path}"
        )

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(real_path, flags)
    except OSError as exc:
        raise ExchangeValidationError(
            f"Unable to open checkpoint {checkpoint_path}: {exc}"
        ) from exc
    try:
        st = os.fstat(fd)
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
            chunk = os.read(fd, DEFAULT_STREAM_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ExchangeQuotaExceededError(
                    f"Checkpoint exceeded streaming cap max_bytes={max_bytes}"
                )
            hasher.update(chunk)
        return hasher.hexdigest()
    finally:
        with suppress(OSError):
            os.close(fd)


def _extract_configured_workers(binding: ResearchBackendBinding) -> int | None:
    raw_rl = binding.resource_limits.get("max_workers")
    if raw_rl is None:
        raw_rl = binding.resource_limits.get("parallelism")
    configured: int | None = None
    if raw_rl is not None:
        if isinstance(raw_rl, bool):
            raise ResearchLaunchError("resource_limits.max_workers cannot be boolean")
        try:
            configured = int(raw_rl)
        except (TypeError, ValueError) as exc:
            raise ResearchLaunchError(f"Invalid resource_limits.max_workers: {raw_rl!r}") from exc
        if configured < 1:
            raise ResearchLaunchError(f"resource_limits.max_workers must be >= 1, got {configured}")

    argv = list(binding.fixed_argv)
    for idx, tok in enumerate(argv):
        lowered = tok.strip().lower()
        val_str: str | None = None
        for flag in _WORKER_FLAG_NAMES:
            if lowered.startswith(f"{flag}="):
                val_str = tok.split("=", 1)[1].strip()
                break
            if lowered == flag and idx + 1 < len(argv):
                val_str = argv[idx + 1].strip()
                break
        if val_str is not None:
            try:
                argv_workers = int(val_str)
            except ValueError as exc:
                raise ResearchLaunchError(
                    f"Invalid worker count flag in fixed_argv: {tok!r}"
                ) from exc
            if argv_workers < 1:
                raise ResearchLaunchError(
                    f"Worker count in fixed_argv must be >= 1, got {argv_workers}"
                )
            configured = argv_workers if configured is None else max(configured, argv_workers)
    return configured


def validate_evolve_binding(
    binding: ResearchBackendBinding,
    *,
    adapter_kind: str,
) -> tuple[str, str, int | None]:
    """Validate pinned reviewed preset, zero overrides, and zero unmanaged child schedulers."""
    for token in binding.fixed_argv:
        stripped = token.strip()
        flag_head = stripped.split("=", 1)[0].lower()
        if flag_head in _FORBIDDEN_OVERRIDE_FLAGS:
            raise ResearchLaunchError(
                f"{adapter_kind} refuses arbitrary config override flag {token!r} in fixed_argv; "
                "pin a reviewed preset in local.yaml backend_bindings instead."
            )
        if flag_head in _FORBIDDEN_SCHEDULER_FLAGS:
            raise ResearchLaunchError(
                f"{adapter_kind} refuses unmanaged child scheduler flag {token!r} in fixed_argv."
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
    if preset_path.is_absolute() and (
        binding.isolation_mode == ResearchIsolationMode.TRUSTED_LOCAL or preset_path.exists()
    ):
        if preset_path.is_symlink() or not preset_path.is_file():
            raise ResearchLaunchError(
                f"{adapter_kind} preset file missing or symlinked: {preset_path}"
            )
        _check_non_world_writable_file(preset_path, label=f"{adapter_kind} preset")
        actual_bytes = _open_regular_file_nofollow_bounded(
            preset_path, max_bytes=DEFAULT_MAX_JSON_BYTES, reject_hardlinks=False
        )
        actual_sha = hashlib.sha256(actual_bytes).hexdigest()
        if actual_sha != preset_sha:
            raise ResearchLaunchError(
                f"{adapter_kind} preset digest mismatch for {preset_path}: "
                f"expected {preset_sha}, actual {actual_sha}."
            )

    configured_workers = _extract_configured_workers(binding)
    return preset, preset_sha, configured_workers


def parse_evolve_lineage_entries(
    raw_bytes: bytes,
    *,
    adapter_prefix: str,
    metric_name: str,
    scratch_dir: Path | None = None,
    require_complete: bool = True,
) -> tuple[list[ParsedEvolveCandidate], int]:
    """Parse JSONL evolutionary lineage records into `ExperimentTrial` + peak workers."""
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
            score = float(raw_score)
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
            if not isinstance(raw_scens, list):
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} scenario_ids must be a list"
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
            if not isinstance(raw_digests, list):
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} evidence_digests must be a list"
                )
            for d in raw_digests:
                if not isinstance(d, str) or not DIGEST_RE.fullmatch(d.strip()):
                    raise ExchangeValidationError(
                        f"Evolutionary lineage line {idx} has invalid digest: {d!r}"
                    )
                evidence_digests.append(d.strip())

        ckpt_rel: str | None = None
        raw_ckpt = obj.get("checkpoint_path") or obj.get("checkpoint_relpath")
        if raw_ckpt is not None:
            if not isinstance(raw_ckpt, str) or not raw_ckpt.strip():
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} has invalid checkpoint_path"
                )
            ckpt_rel = raw_ckpt.strip()
            if scratch_dir is not None:
                ckpt_full = scratch_dir / ckpt_rel
                if ckpt_full.exists() or ckpt_full.is_symlink():
                    ckpt_sha = hash_opaque_checkpoint_file(ckpt_full, root_dir=scratch_dir)
                    if ckpt_sha not in evidence_digests:
                        evidence_digests.append(ckpt_sha)

        raw_ckpt_sha = obj.get("checkpoint_sha256")
        if raw_ckpt_sha is not None:
            if not isinstance(raw_ckpt_sha, str) or not DIGEST_RE.fullmatch(raw_ckpt_sha.strip()):
                raise ExchangeValidationError(
                    f"Evolutionary lineage line {idx} has invalid checkpoint_sha256"
                )
            if raw_ckpt_sha.strip() not in evidence_digests:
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

    observed_peak = max(reported_peak_workers, len(distinct_workers), 1 if candidates else 0)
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
        preset, preset_sha, configured_workers = validate_evolve_binding(
            self._binding, adapter_kind=self.adapter_kind
        )
        effective_workers = (
            configured_workers
            if configured_workers is not None
            else int(request.effective_budget.parallelism)
        )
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
            "max_trials": request.effective_budget.trials,
            "max_workers": effective_workers,
            "reserved_parallelism": request.effective_budget.parallelism,
            "allow_unmanaged_schedulers": False,
            "lineage_relpath": self.lineage_filenames[0],
            "best_patch_relpath": self.patch_filenames[0],
        }
        self._write_scratch_json(staged.scratch_dir, self.config_filename, config_payload)
        self._write_scratch_json(staged.scratch_dir, ".fc-evolve-meta.json", config_payload)

    def _load_meta(self, record: Mapping[str, Any]) -> dict[str, Any]:
        meta_path = Path(str(record["scratch_dir"])) / ".fc-evolve-meta.json"
        parsed, exists, err = read_json_nofollow(meta_path)
        if not exists or err is not None or parsed is None:
            raise ExchangeValidationError(
                f"Missing or corrupt {self.adapter_kind} metadata at {meta_path}: {err}"
            )
        return dict(parsed)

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
            meta_path = Path(str(record["scratch_dir"])) / ".fc-evolve-meta.json"
            parsed, exists, err = read_json_nofollow(meta_path)
            if exists and err is None and parsed is not None:
                raw_w = parsed.get("max_workers")
                if isinstance(raw_w, int) and raw_w >= 1:
                    return raw_w
            return 1

    def _translate_events(
        self,
        record: dict[str, Any],
        *,
        after_seq: int,
    ) -> Sequence[ResearchProgress | ExperimentTrial] | None:
        events_path = Path(str(record["events_path"]))
        if events_path.exists():
            return None
        lineage_path = self._find_lineage_file(record)
        if lineage_path is None:
            return ()
        meta = self._load_meta(record)
        max_bytes = int(record.get("max_output_bytes") or DEFAULT_MAX_JSON_BYTES)
        raw = _open_regular_file_nofollow_bounded(lineage_path, max_bytes=max_bytes)
        parsed_cands, peak_workers = parse_evolve_lineage_entries(
            raw,
            adapter_prefix=self.adapter_kind,
            metric_name=str(meta["metric_name"]),
            scratch_dir=Path(str(record["scratch_dir"])),
            require_complete=False,
        )
        cap = int(meta.get("reserved_parallelism") or meta.get("max_workers") or 1)
        if peak_workers > cap:
            raise ExchangeValidationError(
                f"{self.adapter_kind} observed {peak_workers} concurrent workers, "
                f"exceeding reserved parallelism cap ({cap})."
            )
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
        changed = observed != priors or (
            peak_workers > int(record.get("observed_parallelism") or 0)
        )
        if changed:
            record["prior_seq_hashes"] = {str(k): v for k, v in sorted(observed.items())}
            if peak_workers > 0:
                record["observed_parallelism"] = max(
                    peak_workers, int(record.get("observed_parallelism") or 0)
                )
            self._save_transport_record(record)
        return tuple(out_events)

    def _collect_opaque_checkpoint_hashes(self, scratch_dir: Path) -> dict[str, str]:
        """Hash known checkpoint files in `scratch_dir` strictly as opaque raw bytes."""
        hashes: dict[str, str] = {}
        for fname in self.checkpoint_filenames:
            p = scratch_dir / fname
            if p.exists() or p.is_symlink():
                hashes[fname] = hash_opaque_checkpoint_file(p, root_dir=scratch_dir)
        return hashes

    def _materialize_out_bundle(self, record: dict[str, Any]) -> None:
        out_dir = Path(str(record["out_dir"]))
        scratch_dir = Path(str(record["scratch_dir"]))
        if (out_dir / "bundle.json").exists():
            return

        meta = self._load_meta(record)
        lineage_path = self._find_lineage_file(record)
        if lineage_path is None:
            raise ExchangeValidationError(
                f"{self.adapter_kind} produced neither out/bundle.json nor lineage log."
            )
        max_bytes = int(record.get("max_output_bytes") or DEFAULT_MAX_JSON_BYTES)
        raw_lineage = _open_regular_file_nofollow_bounded(lineage_path, max_bytes=max_bytes)
        candidates, peak_workers = parse_evolve_lineage_entries(
            raw_lineage,
            adapter_prefix=self.adapter_kind,
            metric_name=str(meta["metric_name"]),
            scratch_dir=scratch_dir,
            require_complete=True,
        )
        if not candidates:
            raise ExchangeValidationError(f"{self.adapter_kind} lineage log contains zero trials.")

        cap = int(meta.get("reserved_parallelism") or meta.get("max_workers") or 1)
        if peak_workers > cap:
            raise ExchangeValidationError(
                f"{self.adapter_kind} peak concurrent workers ({peak_workers}) exceeded "
                f"reserved parallelism cap ({cap})."
            )
        hard_trial_limit = int(meta.get("max_trials") or 0)
        if hard_trial_limit > 0 and len(candidates) > hard_trial_limit:
            raise ExchangeValidationError(
                f"{self.adapter_kind} emitted {len(candidates)} trials, exceeding "
                f"max_trials={hard_trial_limit}."
            )

        record["observed_parallelism"] = max(
            peak_workers, int(record.get("observed_parallelism") or 1)
        )
        self._save_transport_record(record)

        trials = tuple(c.trial for c in candidates)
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

        # Export best program diff as content-addressed blob.
        patch_bytes = b""
        for patch_name in self.patch_filenames:
            candidate_patch = scratch_dir / patch_name
            if candidate_patch.exists() or candidate_patch.is_symlink():
                patch_bytes = _open_regular_file_nofollow_bounded(
                    candidate_patch, max_bytes=max_bytes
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

        # Compute opaque SHA-256 digests for checkpoints (NEVER deserialized).
        opaque_checkpoints = self._collect_opaque_checkpoint_hashes(scratch_dir)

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
            f"- **Concurrent Workers**: peak={record['observed_parallelism']} / cap={cap}",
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
        atomic_write_bytes_nofollow(
            out_dir / "bundle.json",
            canonical_json_bytes(bundle),
            state_dir=out_dir,
            file_mode=0o600,
            sync_dir=True,
        )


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
