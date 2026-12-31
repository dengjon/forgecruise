"""Thin, conformance-tested external `ResearchBackend` adapters and registry resolution."""

from __future__ import annotations

import hashlib
import importlib
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from forgecruise._safe_files import (
    atomic_write_bytes_nofollow,
    atomic_write_json_checked,
    ensure_private_dir,
    read_json_nofollow,
)
from forgecruise.config import (
    ResearchBackendBinding,
    ResearchIsolationMode,
    ResearchPolicyConfig,
)
from forgecruise.ports import ResearchBackend, VerifyExecutor
from forgecruise.research.exchange import (
    ExchangeError,
    ExchangeValidationError,
    SealedArtifactBundle,
    StagedExchangePaths,
    _assert_no_symlink_ancestors,
    _open_regular_file_nofollow_bounded,
)
from forgecruise.research.models import (
    MAX_BUNDLE_TRIALS,
    ExperimentTrial,
    ResearchArtifactBundle,
    ResearchJob,
    ResearchProgress,
    ResearchRequest,
    canonical_json_bytes,
    compute_research_policy_sha,
    compute_research_request_sha,
)
from forgecruise.research.process import (
    ContainerResearchAdapter,
    LocalProcessResearchAdapter,
    ResearchBackendError,
    ResearchIsolationViolationError,
    ResearchLaunchError,
    _safe_file_stem,
    create_research_adapter,
    validate_research_dispatch_isolation,
)
from forgecruise.verify_executors import qualify_research_replay_executor

if TYPE_CHECKING:
    from forgecruise.research.adapters.autoresearch import (
        DEFAULT_AUTORESEARCH_MAX_TRIALS,
        AutoresearchAdapter,
        compile_autoresearch_program_md,
        parse_autoresearch_results_tsv,
        validate_autoresearch_binding,
    )
    from forgecruise.research.adapters.discovery import (
        DiscoveryAdapter,
        NormalizedDiscoveryCitation,
        NormalizedDiscoveryReport,
        extract_discovery_claim_from_bundle,
        normalize_discovery_report,
        validate_discovery_binding,
    )
    from forgecruise.research.adapters.evolve import (
        OpenEvolveAdapter,
        ShinkaEvolveAdapter,
        hash_opaque_checkpoint_file,
        parse_evolve_lineage_entries,
        validate_evolve_binding,
    )
    from forgecruise.store import RuntimeStore

REGISTERED_ADAPTER_KINDS: tuple[str, ...] = (
    "local_process",
    "container",
    "autoresearch",
    "openevolve",
    "shinkaevolve",
    "discovery",
)

_TERMINAL_STATES: frozenset[str] = frozenset({"succeeded", "failed", "cancelled"})


def resolve_adapter_kind(backend_name: str, binding: ResearchBackendBinding) -> str:
    """Resolve the canonical registered adapter kind for `(backend_name, binding)`.

    Supports canonical registry keys (`autoresearch`, `openevolve`, `shinkaevolve`,
    `discovery`, `local_process`, `container`), explicit `resource_limits["adapter"]`
    selection for aliased bindings, and generic process/container bindings.
    """
    explicit = binding.resource_limits.get("adapter")
    if explicit is not None:
        if not isinstance(explicit, str) or not explicit.strip():
            raise ResearchLaunchError(
                f"Backend {backend_name!r} has invalid resource_limits.adapter: {explicit!r}"
            )
        normalized = explicit.strip().lower()
        if normalized not in REGISTERED_ADAPTER_KINDS:
            raise ResearchLaunchError(
                f"Backend {backend_name!r} references unregistered adapter kind {normalized!r}; "
                f"registered kinds: {', '.join(REGISTERED_ADAPTER_KINDS)}"
            )
        return normalized

    lowered = backend_name.strip().lower()
    if lowered in REGISTERED_ADAPTER_KINDS:
        return lowered
    if binding.isolation_mode == ResearchIsolationMode.ISOLATED_CONTAINER:
        return "container"
    return "local_process"


class ExternalResearchAdapterBase:
    """Thin out-of-process `ResearchBackend` wrapper over isolation-qualified transport.

    Delegates process/container isolation, prelaunch CAS, crash-safe lookup,
    cancellation, and post-exit bundle sealing to `ContainerResearchAdapter` or
    `LocalProcessResearchAdapter`, while subclasses compile adapter-specific inputs
    in `scratch/` and translate tool-native outputs into `events.jsonl` and `bundle.json`.
    """

    adapter_kind: str = "external"

    def __init__(
        self,
        *,
        backend_name: str,
        binding: ResearchBackendBinding,
        policy: ResearchPolicyConfig,
        state_root: Path,
        store: RuntimeStore | None = None,
        exchange_paths: Mapping[str, StagedExchangePaths] | None = None,
        exchange_resolver: Callable[[ResearchRequest], StagedExchangePaths] | None = None,
        forbidden_host_roots: Sequence[Path] = (),
        docker_bin: str | None = None,
        executes_untrusted_code: bool = True,
        on_launch_intent_persisted: Callable[[ResearchJob], None] | None = None,
    ) -> None:
        self._backend_name = backend_name
        self._binding = binding
        self._policy = policy
        self._state_root = Path(state_root)
        self._meta_dir = self._state_root / "meta"
        self._store = store
        self._exchange_paths: dict[str, StagedExchangePaths] = dict(exchange_paths or {})
        self._exchange_resolver = exchange_resolver
        self._executes_untrusted_code = bool(executes_untrusted_code)

        self._transport: LocalProcessResearchAdapter | ContainerResearchAdapter
        if binding.isolation_mode == ResearchIsolationMode.ISOLATED_CONTAINER:
            self._transport = ContainerResearchAdapter(
                backend_name=backend_name,
                binding=binding,
                policy=policy,
                state_root=state_root,
                store=store,
                exchange_paths=self._exchange_paths,
                exchange_resolver=exchange_resolver,
                forbidden_host_roots=forbidden_host_roots,
                docker_bin=docker_bin,
                executes_untrusted_code=self._executes_untrusted_code,
                on_launch_intent_persisted=on_launch_intent_persisted,
            )
        elif binding.isolation_mode == ResearchIsolationMode.TRUSTED_LOCAL:
            validate_research_dispatch_isolation(
                policy=policy,
                binding=binding,
                adapter_capability=ResearchIsolationMode.TRUSTED_LOCAL,
                executes_untrusted_code=self._executes_untrusted_code,
            )
            self._transport = LocalProcessResearchAdapter(
                backend_name=backend_name,
                binding=binding,
                policy=policy,
                state_root=state_root,
                store=store,
                exchange_paths=self._exchange_paths,
                exchange_resolver=exchange_resolver,
                executes_untrusted_code=self._executes_untrusted_code,
                on_launch_intent_persisted=on_launch_intent_persisted,
            )
        else:  # pragma: no cover - exhaustive enum
            raise ResearchIsolationViolationError(
                f"Unsupported isolation_mode: {binding.isolation_mode!r}"
            )
        # Share the transport's lock so events()/collect()/status()/cancel()/watchers
        # serialize all job-record mutations and never clobber terminal state.
        self._lock: threading.RLock = self._transport._lock
        ensure_private_dir(self._meta_dir, mode=0o700)

    @property
    def isolation_capability(self) -> ResearchIsolationMode:
        return self._transport.isolation_capability

    @property
    def transport(self) -> LocalProcessResearchAdapter | ContainerResearchAdapter:
        return self._transport

    def register_exchange(self, attempt_id: str, staged: StagedExchangePaths) -> None:
        """Register pre-staged exchange paths for `attempt_id`."""
        with self._lock:
            self._exchange_paths[attempt_id] = staged
            self._transport.register_exchange(attempt_id, staged)

    def _resolve_exchange(self, request: ResearchRequest) -> StagedExchangePaths:
        staged = self._exchange_paths.get(request.attempt_id)
        if staged is not None:
            return staged
        if self._exchange_resolver is not None:
            resolved = self._exchange_resolver(request)
            self.register_exchange(request.attempt_id, resolved)
            return resolved
        raise ResearchLaunchError(
            f"No staged exchange registered for attempt_id={request.attempt_id!r}"
        )

    def _validate_before_start(
        self,
        request: ResearchRequest,
        staged: StagedExchangePaths,
    ) -> None:
        """Validate adapter-specific binding, isolation, and request invariants fail-closed."""

    def _prepare_scratch(
        self,
        request: ResearchRequest,
        staged: StagedExchangePaths,
    ) -> None:
        """Prepare adapter-specific scratch files before delegating launch to transport."""

    def _translate_events(
        self,
        record: dict[str, Any],
        *,
        after_seq: int,
    ) -> Sequence[ResearchProgress | ExperimentTrial] | None:
        """Optional hook translating native tool logs into incremental events.

        Return `None` to fall back to `self._transport.events(...)`.
        """
        _ = (record, after_seq)
        return None

    def _trial_limit(self, request: ResearchRequest, *, default: int = MAX_BUNDLE_TRIALS) -> int:
        policy_limit = self._policy.max_budget.trials if self._policy.max_budget else 0
        requested = request.effective_budget.trials or policy_limit or default
        return min(requested, policy_limit or MAX_BUNDLE_TRIALS, MAX_BUNDLE_TRIALS)

    def _prepare_output(self, out_dir: Path, meta: Mapping[str, Any]) -> Path:
        blobs = out_dir / "blobs"
        _assert_no_symlink_ancestors(blobs, label="out/blobs")
        if not meta.get("pending_bundle_sha"):
            for name in ("bundle.json", "events.jsonl"):
                path = out_dir / name
                if path.is_symlink() or path.exists():
                    raise ExchangeValidationError(
                        f"{self.adapter_kind} worker must not pre-create out/{name}."
                    )
        blobs.mkdir(exist_ok=True)
        return blobs

    def _publish_bundle(
        self, out_dir: Path, meta: dict[str, Any], events: bytes, bundle: ResearchArtifactBundle
    ) -> None:
        """Pin the exact publication in private state before either journal or manifest appears."""
        payload = canonical_json_bytes(bundle)
        digest = hashlib.sha256(payload).hexdigest()
        attempt_id = str(meta["attempt_id"])
        if "pending_bundle_sha" not in meta:
            meta["pending_bundle_sha"] = digest
            self._write_controller_meta(attempt_id, meta)
        elif meta["pending_bundle_sha"] != digest:
            raise ExchangeValidationError("Research output changed during bundle recovery")
        for name, data in (("events.jsonl", events), ("bundle.json", payload)):
            path = out_dir / name
            if path.is_symlink() or path.exists():
                if _open_regular_file_nofollow_bounded(path, max_bytes=len(data)) != data:
                    raise ExchangeValidationError(
                        f"Controller-owned {name} changed during recovery"
                    )
                continue
            atomic_write_bytes_nofollow(
                path, data, state_dir=out_dir, file_mode=0o600, sync_dir=True
            )
        del meta["pending_bundle_sha"]
        meta["bundle_materialized"] = True
        self._write_controller_meta(attempt_id, meta)

    def _materialize_out_bundle(self, record: dict[str, Any]) -> None:
        """Optional hook materializing `out/events.jsonl`, blobs, and `out/bundle.json`."""
        _ = record

    def observed_parallelism(self, job_handle: str) -> int:
        """Return observed peak concurrent worker count for `job_handle`."""
        _ = job_handle
        return 1

    def ensure_started(self, request: ResearchRequest) -> ResearchJob:
        """Validate invariants, prepare scratch workspace, and idempotently launch job."""
        validate_research_dispatch_isolation(
            policy=self._policy,
            binding=self._binding,
            adapter_capability=self.isolation_capability,
            executes_untrusted_code=self._executes_untrusted_code,
        )
        request_sha = compute_research_request_sha(request)
        with self._lock:
            existing = self.lookup(request.attempt_id, request_sha=request_sha)
            if existing is not None:
                if existing.state in {"running", "succeeded", "failed", "cancelled"}:
                    return existing
                raise ResearchLaunchError(
                    f"Existing launching intent found for {request.attempt_id!r} "
                    f"(job_handle={existing.job_handle!r}); reconcile or cancel before relaunch."
                )
            staged = self._resolve_exchange(request)
            self._validate_before_start(request, staged)
            self._prepare_scratch(request, staged)
            return self._transport.ensure_started(request)

    def lookup(
        self,
        attempt_id: str,
        *,
        request_sha: str | None = None,
        epoch: int | None = None,
    ) -> ResearchJob | None:
        """Return known job, `None` ONLY on confirmed absence, or raise UncertainError."""
        return self._transport.lookup(attempt_id, request_sha=request_sha, epoch=epoch)

    def status(self, job_handle: str) -> ResearchJob:
        """Return live or terminal status snapshot for `job_handle`."""
        return self._transport.status(job_handle)

    def events(
        self,
        job_handle: str,
        *,
        after_seq: int = 0,
    ) -> Sequence[ResearchProgress | ExperimentTrial]:
        """Stream ordered, per-sequence hash-verified progress/trial events after `after_seq`."""
        with self._lock:
            record = self._transport._read_record_by_handle(job_handle)
            translated = self._translate_events(record, after_seq=after_seq)
            if translated is not None:
                return translated
            return self._transport.events(job_handle, after_seq=after_seq)

    def collect_sealed(self, job_handle: str) -> SealedArtifactBundle:
        """Translate native outputs post-exit and seal `out/` into immutable controller storage."""
        current = self.status(job_handle)
        with self._lock:
            record = self._transport._read_record_by_handle(job_handle)
            if record.get("cancel_unconfirmed"):
                raise ResearchBackendError(
                    f"Cannot collect artifacts for {job_handle!r}: wall-clock cancellation "
                    "was unconfirmed and the writer may still be mutating out/."
                )
            if current.state not in _TERMINAL_STATES:
                raise ResearchBackendError(
                    f"Cannot collect artifacts for {job_handle!r} while job is still "
                    f"{current.state!r}; wait for writer termination or cancel first."
                )
            try:
                self._materialize_out_bundle(record)
            except (OSError, ValueError) as exc:
                raise ExchangeValidationError(
                    f"Failed to materialize {self.adapter_kind} output: {exc}"
                ) from exc
        return self._transport.collect_sealed(job_handle)

    def collect(self, job_handle: str) -> ResearchArtifactBundle:
        """Collect and return the immutable `ResearchArtifactBundle` for `job_handle`."""
        return self.collect_sealed(job_handle).bundle

    def cancel(self, job_handle: str, *, reason: str = "") -> ResearchJob:
        """Request confirmed idempotent cancellation of `job_handle`."""
        return self._transport.cancel(job_handle, reason=reason)

    def _controller_meta_path(self, attempt_id: str) -> Path:
        stem = _safe_file_stem(attempt_id, label="attempt_id")
        return self._meta_dir / f"{stem}.json"

    def _write_controller_meta(self, attempt_id: str, payload: Mapping[str, Any]) -> Path:
        """Persist controller-trusted metadata strictly outside worker-writable mounts."""
        ensure_private_dir(self._meta_dir, mode=0o700)
        dest = self._controller_meta_path(attempt_id)
        atomic_write_json_checked(dest, dict(payload), state_dir=self._state_root)
        return dest

    def _read_controller_meta(self, attempt_id: str) -> dict[str, Any]:
        """Read controller-trusted metadata from private state_root (never from scratch/)."""
        path = self._controller_meta_path(attempt_id)
        parsed, exists, err = read_json_nofollow(path)
        if not exists or err is not None or parsed is None:
            raise ExchangeValidationError(
                f"Missing or corrupt controller-private {self.adapter_kind} metadata at "
                f"{path}: {err}"
            )
        return dict(parsed)

    def _update_transport_record_fields(
        self,
        attempt_id: str,
        updates: Mapping[str, Any],
    ) -> None:
        """Atomically update selected fields on the live transport record under shared lock."""
        with self._lock:
            live = self._transport._read_record_by_attempt(attempt_id)
            if live is None:
                return
            live.update(updates)
            self._transport._write_record(live)

    def _write_scratch_json(
        self,
        scratch_dir: Path,
        filename: str,
        payload: Mapping[str, Any],
    ) -> Path:
        dest = scratch_dir / filename
        atomic_write_json_checked(dest, dict(payload), state_dir=scratch_dir)
        return dest


def validate_registered_backend_binding(
    *,
    backend_name: str,
    policy: ResearchPolicyConfig,
    verify_executor: VerifyExecutor | None = None,
    expected_policy_sha: str | None = None,
    allow_discovery_egress: bool = False,
) -> tuple[str, ResearchBackendBinding, str]:
    """Validate `backend_name` allowlist, `local.yaml` binding, `policy_sha`, and paired isolation.

    Returns `(adapter_kind, binding, computed_policy_sha)` or raises fail-closed.
    """
    if backend_name not in policy.allowed_backends:
        raise ResearchIsolationViolationError(
            f"Research backend {backend_name!r} is not listed in research_policy.allowed_backends"
        )
    binding = policy.backend_bindings.get(backend_name)
    if binding is None:
        raise ResearchLaunchError(
            f"Research backend {backend_name!r} has no machine-local binding in "
            "research_policy.backend_bindings (local.yaml)"
        )
    adapter_kind = resolve_adapter_kind(backend_name, binding)

    if adapter_kind == "local_process" and (
        binding.isolation_mode != ResearchIsolationMode.TRUSTED_LOCAL
    ):
        raise ResearchIsolationViolationError(
            f"Backend {backend_name!r} uses adapter 'local_process' which requires "
            "isolation_mode='trusted_local'."
        )
    if adapter_kind == "container" and (
        binding.isolation_mode != ResearchIsolationMode.ISOLATED_CONTAINER
    ):
        raise ResearchIsolationViolationError(
            f"Backend {backend_name!r} uses adapter 'container' which requires "
            "isolation_mode='isolated_container'."
        )

    validate_research_dispatch_isolation(
        policy=policy,
        binding=binding,
        adapter_capability=binding.isolation_mode,
        executes_untrusted_code=True,
    )

    try:
        computed_policy_sha = compute_research_policy_sha(
            backend=backend_name,
            policy=policy,
            backend_binding=binding,
        )
    except (ValueError, TypeError) as exc:
        raise ResearchLaunchError(
            f"Invalid research policy_sha inputs for {backend_name!r}: {exc}"
        ) from exc

    if expected_policy_sha is not None and expected_policy_sha != computed_policy_sha:
        raise ResearchIsolationViolationError(
            f"Research policy_sha mismatch for {backend_name!r}: "
            f"expected {expected_policy_sha}, computed {computed_policy_sha}."
        )

    if adapter_kind == "autoresearch":
        from forgecruise.research.adapters.autoresearch import validate_autoresearch_binding

        validate_autoresearch_binding(binding)
    elif adapter_kind in {"openevolve", "shinkaevolve"}:
        from forgecruise.research.adapters.evolve import validate_evolve_binding

        validate_evolve_binding(binding, adapter_kind=adapter_kind)
    elif adapter_kind == "discovery":
        from forgecruise.research.adapters.discovery import validate_discovery_binding

        validate_discovery_binding(
            binding,
            policy=policy,
            allow_egress=allow_discovery_egress,
        )

    # Qualify paired replay executor BEFORE search invocation for non-Discovery (Type B/C) backends.
    if verify_executor is not None and adapter_kind != "discovery":
        qualify_research_replay_executor(
            verify_executor,
            require_isolated=policy.require_isolated_for_untrusted,
            search_isolation=binding.isolation_mode,
        )

    return adapter_kind, binding, computed_policy_sha


def create_registered_research_adapter(
    *,
    backend_name: str,
    policy: ResearchPolicyConfig,
    state_root: Path,
    store: RuntimeStore | None = None,
    verify_executor: VerifyExecutor | None = None,
    expected_policy_sha: str | None = None,
    exchange_paths: Mapping[str, StagedExchangePaths] | None = None,
    exchange_resolver: Callable[[ResearchRequest], StagedExchangePaths] | None = None,
    forbidden_host_roots: Sequence[Path] = (),
    docker_bin: str | None = None,
    allow_discovery_egress: bool = False,
) -> ResearchBackend:
    """Resolve and construct a registered `ResearchBackend` from trusted `local.yaml` bindings."""
    adapter_kind, binding, _policy_sha = validate_registered_backend_binding(
        backend_name=backend_name,
        policy=policy,
        verify_executor=verify_executor,
        expected_policy_sha=expected_policy_sha,
        allow_discovery_egress=allow_discovery_egress,
    )

    if adapter_kind == "autoresearch":
        from forgecruise.research.adapters.autoresearch import AutoresearchAdapter

        return AutoresearchAdapter(
            backend_name=backend_name,
            binding=binding,
            policy=policy,
            state_root=state_root,
            store=store,
            exchange_paths=exchange_paths,
            exchange_resolver=exchange_resolver,
            forbidden_host_roots=forbidden_host_roots,
            docker_bin=docker_bin,
        )
    if adapter_kind == "openevolve":
        from forgecruise.research.adapters.evolve import OpenEvolveAdapter

        return OpenEvolveAdapter(
            backend_name=backend_name,
            binding=binding,
            policy=policy,
            state_root=state_root,
            store=store,
            exchange_paths=exchange_paths,
            exchange_resolver=exchange_resolver,
            forbidden_host_roots=forbidden_host_roots,
            docker_bin=docker_bin,
        )
    if adapter_kind == "shinkaevolve":
        from forgecruise.research.adapters.evolve import ShinkaEvolveAdapter

        return ShinkaEvolveAdapter(
            backend_name=backend_name,
            binding=binding,
            policy=policy,
            state_root=state_root,
            store=store,
            exchange_paths=exchange_paths,
            exchange_resolver=exchange_resolver,
            forbidden_host_roots=forbidden_host_roots,
            docker_bin=docker_bin,
        )
    if adapter_kind == "discovery":
        from forgecruise.research.adapters.discovery import DiscoveryAdapter

        return DiscoveryAdapter(
            backend_name=backend_name,
            binding=binding,
            policy=policy,
            state_root=state_root,
            store=store,
            exchange_paths=exchange_paths,
            exchange_resolver=exchange_resolver,
            forbidden_host_roots=forbidden_host_roots,
            docker_bin=docker_bin,
            allow_egress=allow_discovery_egress,
        )
    return create_research_adapter(
        backend_name=backend_name,
        policy=policy,
        state_root=state_root,
        store=store,
        exchange_paths=exchange_paths,
        exchange_resolver=exchange_resolver,
        forbidden_host_roots=forbidden_host_roots,
        docker_bin=docker_bin,
        executes_untrusted_code=True,
    )


def _is_world_writable_mode(mode: int) -> bool:
    return bool(mode & 0o002)


def _check_non_world_writable_file(path: Path, *, label: str) -> None:
    """Reject world-writable files (and non-sticky world-writable parent dirs) fail-closed."""
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise ResearchLaunchError(f"Unable to inspect {label} at {path}: {exc}") from exc
    if _is_world_writable_mode(st.st_mode):
        raise ResearchIsolationViolationError(
            f"Refusing world-writable {label} (mode={oct(st.st_mode & 0o777)}): {path}"
        )
    try:
        parent_st = os.lstat(path.parent)
    except OSError:
        return
    if _is_world_writable_mode(parent_st.st_mode) and not (parent_st.st_mode & 0o1000):
        raise ResearchIsolationViolationError(
            f"Refusing {label} inside non-sticky world-writable directory {path.parent}"
        )


_LAZY_EXPORTS: dict[str, str] = {
    "DEFAULT_AUTORESEARCH_MAX_TRIALS": "forgecruise.research.adapters.autoresearch",
    "AutoresearchAdapter": "forgecruise.research.adapters.autoresearch",
    "compile_autoresearch_program_md": "forgecruise.research.adapters.autoresearch",
    "parse_autoresearch_results_tsv": "forgecruise.research.adapters.autoresearch",
    "validate_autoresearch_binding": "forgecruise.research.adapters.autoresearch",
    "OpenEvolveAdapter": "forgecruise.research.adapters.evolve",
    "ShinkaEvolveAdapter": "forgecruise.research.adapters.evolve",
    "hash_opaque_checkpoint_file": "forgecruise.research.adapters.evolve",
    "parse_evolve_lineage_entries": "forgecruise.research.adapters.evolve",
    "validate_evolve_binding": "forgecruise.research.adapters.evolve",
    "DiscoveryAdapter": "forgecruise.research.adapters.discovery",
    "NormalizedDiscoveryCitation": "forgecruise.research.adapters.discovery",
    "NormalizedDiscoveryReport": "forgecruise.research.adapters.discovery",
    "extract_discovery_claim_from_bundle": "forgecruise.research.adapters.discovery",
    "normalize_discovery_report": "forgecruise.research.adapters.discovery",
    "validate_discovery_binding": "forgecruise.research.adapters.discovery",
}


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value


__all__ = [
    "DEFAULT_AUTORESEARCH_MAX_TRIALS",
    "REGISTERED_ADAPTER_KINDS",
    "AutoresearchAdapter",
    "DiscoveryAdapter",
    "ExchangeError",
    "ExternalResearchAdapterBase",
    "NormalizedDiscoveryCitation",
    "NormalizedDiscoveryReport",
    "OpenEvolveAdapter",
    "ShinkaEvolveAdapter",
    "compile_autoresearch_program_md",
    "create_registered_research_adapter",
    "extract_discovery_claim_from_bundle",
    "hash_opaque_checkpoint_file",
    "normalize_discovery_report",
    "parse_autoresearch_results_tsv",
    "parse_evolve_lineage_entries",
    "resolve_adapter_kind",
    "validate_autoresearch_binding",
    "validate_discovery_binding",
    "validate_evolve_binding",
    "validate_registered_backend_binding",
]
