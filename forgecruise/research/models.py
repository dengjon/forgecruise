"""Strict, non-coercing Pydantic v2 wire contracts and canonical hashers for Research."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    field_validator,
    model_validator,
)

SPEC_ID_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]{2,8})?-\d{3,}$")
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
GIT_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$")

MAX_TEXT_LENGTH = 4096
MAX_SCENARIO_IDS = 128
MAX_EVIDENCE_DIGESTS = 128
MAX_BUNDLE_FILES = 1024
MAX_BUNDLE_TRIALS = 4096
MAX_PLAN_COMMITMENTS = 64
MAX_BACKEND_IDENTITY_FIELDS = 64

SQLITE_INT64_MIN = -(2**63)
SQLITE_INT64_MAX = (2**63) - 1
INT32_MIN = -(2**31)
INT32_MAX = (2**31) - 1

SELF_HASH_EXCLUDED_FIELDS: frozenset[str] = frozenset({"self_sha"})

ResearchAttemptSubstate = Literal[
    "staging",
    "launching",
    "executing",
    "collecting",
    "auditing",
    "awaiting_decision",
    "decided",
    "cancelled",
    "failed",
    "closed",
]

TERMINAL_RESEARCH_SUBSTATES: frozenset[str] = frozenset(
    {"decided", "cancelled", "failed", "closed"}
)

_VALID_ISOLATION_MODES: frozenset[str] = frozenset({"trusted_local", "isolated_container"})


class FrozenStrMap(Mapping[str, str]):
    """Immutable, hashable string-to-string mapping for frozen content-addressed WireModels."""

    __slots__ = ("_data", "_hash")

    def __init__(self, data: Mapping[str, str] | None = None) -> None:
        self._data: dict[str, str] = dict(data) if data is not None else {}
        self._hash = hash(tuple(sorted(self._data.items())))

    def __getitem__(self, key: str) -> str:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __hash__(self) -> int:
        return self._hash

    def __repr__(self) -> str:
        return f"FrozenStrMap({self._data!r})"


def _empty_frozen_str_map() -> Mapping[str, str]:
    return FrozenStrMap({})


def _bounded_list_to_tuple(max_len: int) -> Callable[[Any], Any]:
    """Reject oversized lists/tuples before allocation and accept JSON/YAML lists as tuples."""

    def _convert(value: Any) -> Any:
        if isinstance(value, (list, tuple)):
            if len(value) > max_len:
                raise ValueError(f"Sequence cannot exceed {max_len} items (got {len(value)})")
            return tuple(value) if isinstance(value, list) else value
        return value

    return _convert


def _bounded_mapping_precheck(max_len: int) -> Callable[[Any], Any]:
    """Reject oversized mappings before per-entry regex validation."""

    def _check(value: Any) -> Any:
        if isinstance(value, Mapping):
            if len(value) > max_len:
                raise ValueError(f"Mapping cannot exceed {max_len} entries (got {len(value)})")
            return dict(value)
        return value

    return _check


def _freeze_str_map(value: Mapping[str, str]) -> Mapping[str, str]:
    return value if isinstance(value, FrozenStrMap) else FrozenStrMap(value)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _reject_nul_and_validate_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Text field cannot contain NUL bytes")
    return value


def _validate_finite_float(value: float) -> float:
    if not math.isfinite(value):
        raise ValueError("Float value must be finite")
    return value


Digest = Annotated[
    str,
    Field(pattern=DIGEST_RE.pattern, min_length=64, max_length=64),
]
GitOid = Annotated[
    str,
    Field(pattern=GIT_OID_RE.pattern, min_length=40, max_length=64),
]
Key = Annotated[
    str,
    Field(pattern=KEY_RE.pattern, min_length=1, max_length=128),
]
Text = Annotated[
    str,
    Field(min_length=1, max_length=MAX_TEXT_LENGTH),
]
Positive = Annotated[
    int,
    Field(ge=1, le=10**12),
]
Count = Annotated[
    int,
    Field(ge=0, le=10**12),
]
SeedInt = Annotated[
    int,
    Field(ge=SQLITE_INT64_MIN, le=SQLITE_INT64_MAX),
]
ExitCodeInt = Annotated[
    int,
    Field(ge=INT32_MIN, le=INT32_MAX),
]
FiniteFloat = Annotated[
    float,
    Field(allow_inf_nan=False),
]
UnitText = Annotated[
    str,
    Field(min_length=1, max_length=64),
]
ArtifactPath = Annotated[
    str,
    Field(min_length=1, max_length=512),
]


class WireModel(BaseModel):
    """Strict, frozen, extra-forbid base model for all research wire contracts."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        allow_inf_nan=False,
        str_strip_whitespace=True,
    )


class ResearchBudget(WireModel):
    """Bounded multi-dimensional resource budget for a research attempt."""

    wall_seconds: Positive
    cpu_seconds: Count = 0
    gpu_seconds: Count = 0
    tokens: Count = 0
    trials: Count = 0
    parallelism: Positive = 1
    output_bytes: Positive = 64 * 1024 * 1024


class DiscoveryTask(WireModel):
    """Type A research regime: Discovery / Framing before implementation."""

    mode: Literal["A"] = "A"
    decision_blocked: Text
    source_set_sha: Digest
    rubric_sha: Digest

    @field_validator("decision_blocked")
    @classmethod
    def _check_text(cls, value: str) -> str:
        return _reject_nul_and_validate_text(value)


class OptimizationTask(WireModel):
    """Type B research regime: Scalar / Pareto metric optimization."""

    mode: Literal["B"] = "B"
    metric_name: Key
    unit: UnitText
    direction: Literal["maximize", "minimize"]
    min_effect: Annotated[float, Field(ge=0.0, allow_inf_nan=False)]
    evaluation_plan_sha: Digest

    @field_validator("unit")
    @classmethod
    def _check_unit(cls, value: str) -> str:
        return _reject_nul_and_validate_text(value)

    @field_validator("min_effect")
    @classmethod
    def _check_finite(cls, value: float) -> float:
        return _validate_finite_float(value)


class FeasibilityTask(WireModel):
    """Type C research regime: Falsifiable engineering feasibility spike."""

    mode: Literal["C"] = "C"
    baseline_h0: Text
    intervention_h1: Text
    falsifier: Text
    evaluation_plan_sha: Digest

    @field_validator("baseline_h0", "intervention_h1", "falsifier")
    @classmethod
    def _check_texts(cls, value: str) -> str:
        return _reject_nul_and_validate_text(value)


ResearchTask = Annotated[
    DiscoveryTask | OptimizationTask | FeasibilityTask,
    Field(discriminator="mode"),
]


class ResearchContract(WireModel):
    """Versioned research contract embedded in opt-in `SPIKE` Spec frontmatter."""

    version: Literal[1] = 1
    question: Text
    backend: Key
    policy_sha: Digest
    budget: ResearchBudget
    task: ResearchTask
    stage_two: Literal["none", "external_attestation_required"] = "none"

    @field_validator("question")
    @classmethod
    def _check_question(cls, value: str) -> str:
        return _reject_nul_and_validate_text(value)


class ResearchSeedBinding(WireModel):
    """Cryptographic binding tying a follow-up delivery Spec to an audited research seed."""

    source_spec_id: Key
    source_attempt_id: Key
    audit_sha: Digest
    base_oid: GitOid
    seed_patch_sha: Digest
    evidence_sha: Digest

    @field_validator("source_spec_id")
    @classmethod
    def _validate_source_spec_id(cls, value: str) -> str:
        if not SPEC_ID_RE.match(value):
            raise ValueError(
                "source_spec_id must match '<PREFIX>[-<SCOPE>]-<NNN>' "
                f"(e.g. 'SPIKE-001'), got {value!r}"
            )
        return value


class ResearchRequest(WireModel):
    """Immutable, content-addressed execution request dispatched to a `ResearchBackend`."""

    project_id: Key
    spec_id: Key
    run_id: Key
    attempt_id: Key
    epoch: Positive
    spec_sha: Digest
    base_oid: GitOid
    input_manifest_sha: Digest
    effective_budget: ResearchBudget
    contract: ResearchContract
    backend_identity: Annotated[
        Mapping[Key, Text],
        Field(max_length=MAX_BACKEND_IDENTITY_FIELDS),
        BeforeValidator(_bounded_mapping_precheck(MAX_BACKEND_IDENTITY_FIELDS)),
        AfterValidator(_freeze_str_map),
        PlainSerializer(lambda m: dict(m), return_type=dict[str, str]),
    ] = Field(default_factory=_empty_frozen_str_map)
    plan_commitments: Annotated[
        Mapping[Key, Digest],
        Field(max_length=MAX_PLAN_COMMITMENTS),
        BeforeValidator(_bounded_mapping_precheck(MAX_PLAN_COMMITMENTS)),
        AfterValidator(_freeze_str_map),
        PlainSerializer(lambda m: dict(m), return_type=dict[str, str]),
    ] = Field(default_factory=_empty_frozen_str_map)

    @field_validator("spec_id")
    @classmethod
    def _validate_spec_id(cls, value: str) -> str:
        if not SPEC_ID_RE.match(value):
            raise ValueError(f"Invalid spec_id in ResearchRequest: {value!r}")
        return value

    @field_validator("backend_identity")
    @classmethod
    def _validate_backend_identity(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        for v in value.values():
            _reject_nul_and_validate_text(v)
        return value


class ResearchArtifact(WireModel):
    """Content-addressed artifact entry produced inside a `ResearchArtifactBundle`."""

    path: ArtifactPath
    sha256: Digest
    size_bytes: Count
    media_type: Key = "application/octet-stream"
    role: Literal["report", "journal", "patch", "evidence", "metric", "log", "other"] = "evidence"

    @field_validator("path")
    @classmethod
    def _validate_artifact_path(cls, value: str) -> str:
        if "\x00" in value or "\\" in value:
            raise ValueError(f"Artifact path contains forbidden characters: {value!r}")
        cleaned = value
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        if not cleaned or cleaned.startswith("/"):
            raise ValueError(f"Artifact path must be a non-empty relative path: {value!r}")
        parts = PurePosixPath(cleaned).parts
        if not parts or any(part in {".", ".."} for part in parts):
            raise ValueError(f"Artifact path must not contain traversal segments: {value!r}")
        return cleaned


class ExperimentTrial(WireModel):
    """Structured single-trial record emitted by a research backend."""

    trial_id: Key
    parent_trial_id: Key | None = None
    seq: Count
    candidate_sha: Digest | None = None
    seed: SeedInt | None = None
    scenario_ids: Annotated[
        tuple[Key, ...],
        BeforeValidator(_bounded_list_to_tuple(MAX_SCENARIO_IDS)),
        Field(max_length=MAX_SCENARIO_IDS),
    ] = ()
    claimed_score: FiniteFloat | None = None
    state: Literal["queued", "running", "completed", "failed", "pruned", "invalid"]
    evidence_digests: Annotated[
        tuple[Digest, ...],
        BeforeValidator(_bounded_list_to_tuple(MAX_EVIDENCE_DIGESTS)),
        Field(max_length=MAX_EVIDENCE_DIGESTS),
    ] = ()

    @field_validator("claimed_score")
    @classmethod
    def _check_claimed_score(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return _validate_finite_float(value)


class ResearchArtifactBundle(WireModel):
    """Immutable collected evidence bundle returned by `ResearchBackend.collect`."""

    request_sha: Digest
    journal_sha: Digest
    final_seq: Count
    files: Annotated[
        tuple[ResearchArtifact, ...],
        BeforeValidator(_bounded_list_to_tuple(MAX_BUNDLE_FILES)),
        Field(max_length=MAX_BUNDLE_FILES),
    ] = ()
    trials: Annotated[
        tuple[ExperimentTrial, ...],
        BeforeValidator(_bounded_list_to_tuple(MAX_BUNDLE_TRIALS)),
        Field(max_length=MAX_BUNDLE_TRIALS),
    ] = ()
    report_sha: Digest
    finalist_patch_sha: Digest | None = None


class ResearchProgress(WireModel):
    """Ordered progress event streamed or polled from a `ResearchBackend`."""

    attempt_id: Key
    seq: Count
    substate: ResearchAttemptSubstate
    completed_trials: Count = 0
    wall_seconds_used: Count = 0
    message: Text | None = None
    recorded_at: Key

    @field_validator("message")
    @classmethod
    def _check_message(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _reject_nul_and_validate_text(value)


class ResearchJob(WireModel):
    """Backend job handle and lifecycle status snapshot."""

    attempt_id: Key
    backend: Key
    job_handle: Key
    request_sha: Digest
    state: Literal["launching", "running", "succeeded", "failed", "cancelled"]
    started_at: Key | None = None
    finished_at: Key | None = None
    exit_code: ExitCodeInt | None = None
    detail: Text | None = None

    @field_validator("detail")
    @classmethod
    def _check_detail(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _reject_nul_and_validate_text(value)


class ResearchVerdict(WireModel):
    """Audited evidence verdict grounding a human `SynthesisDecision`."""

    bundle_sha: Digest
    audit_sha: Digest
    finding: Literal["framed", "supported", "falsified", "inconclusive", "invalid"]
    rationale: Text
    reusable_patch: bool = False

    @field_validator("rationale")
    @classmethod
    def _check_rationale(cls, value: str) -> str:
        return _reject_nul_and_validate_text(value)

    @model_validator(mode="after")
    def _check_reusable_patch_admissibility(self) -> ResearchVerdict:
        if self.reusable_patch and self.finding != "supported":
            raise ValueError(
                "reusable_patch may only be True when finding is 'supported', "
                f"got finding={self.finding!r}"
            )
        return self


class SynthesisDecision(WireModel):
    """Human Gate #5 synthesis decision enforcing finding-to-action admissibility."""

    verdict: ResearchVerdict
    action: Literal["PROMOTE", "REWRITE", "DROP", "DEFER"]
    proposal_sha: Digest | None = None
    revision: Positive = 1

    @model_validator(mode="after")
    def _check_decision_admissibility(self) -> SynthesisDecision:
        if self.action == "PROMOTE":
            if self.verdict.finding not in {"framed", "supported"}:
                raise ValueError(
                    f"Action 'PROMOTE' is inadmissible for finding {self.verdict.finding!r}; "
                    "only 'framed' or 'supported' findings may be promoted."
                )
            if self.proposal_sha is None:
                raise ValueError("Action 'PROMOTE' requires a non-null proposal_sha.")
        elif self.action == "REWRITE":
            if self.proposal_sha is None:
                raise ValueError("Action 'REWRITE' requires a non-null proposal_sha.")
        elif self.proposal_sha is not None:
            raise ValueError(f"Action {self.action!r} must not include a proposal_sha.")
        return self


# ----------------------------------------------------------------------
# Canonical JSON Serialization & Deterministic Digest Helpers
# ----------------------------------------------------------------------


def _prepare_canonical_payload(
    value: Any,
    *,
    exclude_fields: Collection[str] = (),
) -> Any:
    excluded = set(exclude_fields)
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude=excluded if excluded else None)
    if isinstance(value, Mapping):
        return {k: v for k, v in value.items() if k not in excluded}
    return value


def canonical_json_str(
    value: Any,
    *,
    exclude_fields: Collection[str] = (),
) -> str:
    """Serialize `value` into canonical UTF-8 JSON (`sort_keys=True`, compact, no NaN/Inf)."""
    payload = _prepare_canonical_payload(value, exclude_fields=exclude_fields)
    return json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def canonical_json_bytes(
    value: Any,
    *,
    exclude_fields: Collection[str] = (),
) -> bytes:
    """Return canonical UTF-8 JSON bytes for deterministic content addressing."""
    return canonical_json_str(value, exclude_fields=exclude_fields).encode("utf-8")


def sha256_canonical_json(
    value: Any,
    *,
    exclude_fields: Collection[str] = SELF_HASH_EXCLUDED_FIELDS,
) -> str:
    """Return lowercase 64-hex SHA-256 over canonical JSON (excluding self-hash fields)."""
    return hashlib.sha256(canonical_json_bytes(value, exclude_fields=exclude_fields)).hexdigest()


def compute_research_request_sha(request: ResearchRequest) -> str:
    """Compute canonical SHA-256 digest of a `ResearchRequest`."""
    return sha256_canonical_json(request, exclude_fields=SELF_HASH_EXCLUDED_FIELDS)


def compute_research_bundle_sha(bundle: ResearchArtifactBundle) -> str:
    """Compute canonical SHA-256 digest of a `ResearchArtifactBundle`."""
    return sha256_canonical_json(bundle, exclude_fields=SELF_HASH_EXCLUDED_FIELDS)


def compute_research_decision_sha(decision: SynthesisDecision) -> str:
    """Compute canonical SHA-256 digest of a `SynthesisDecision`."""
    return sha256_canonical_json(decision, exclude_fields=SELF_HASH_EXCLUDED_FIELDS)


def _normalize_docs_subdir_for_policy_sha(raw: Any, *, default: str, field_name: str) -> str:
    if raw is None:
        return default
    if not isinstance(raw, str) or _has_control_chars(raw):
        raise ValueError(f"{field_name} must be a relative path string without control characters")
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.rstrip("/")
    if not cleaned or cleaned == ".":
        raise ValueError(f"{field_name} must name a non-empty relative subdirectory")
    if cleaned.startswith(("/", "~")) or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise ValueError(f"{field_name} must be a relative subdirectory path: {raw!r}")
    parts = PurePosixPath(cleaned).parts
    if not parts or any(part in {".", ".."} for part in parts):
        raise ValueError(f"{field_name} cannot contain '.' or '..' traversal segments: {raw!r}")
    if parts[0] in {".git", ".forgecruise"}:
        raise ValueError(
            f"{field_name} cannot target reserved metadata directory {parts[0]!r}: {raw!r}"
        )
    return cleaned


def _require_strict_bool(value: Any, *, default: bool, field_name: str) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a boolean, got {type(value).__name__}")
    return value


def _require_str_sequence(
    value: Any,
    *,
    field_name: str,
    strip: bool = False,
    reject_empty: bool = False,
) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError(f"{field_name} must be a list/sequence of strings")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or _has_control_chars(item):
            raise ValueError(f"{field_name} entries must be strings without control characters")
        entry = item.strip() if strip else item
        if reject_empty and not entry:
            raise ValueError(f"{field_name} entries cannot be empty")
        result.append(entry)
    return result


def _normalize_optional_stripped_str(value: Any, *, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _has_control_chars(value):
        raise ValueError(f"{field_name} must be a string without control characters")
    cleaned = value.strip()
    return cleaned or None


def _normalize_binding_for_policy_sha(binding: Any) -> dict[str, Any] | None:
    if binding is None:
        return None
    if isinstance(binding, BaseModel):
        raw: dict[str, Any] = binding.model_dump(mode="json")
    elif isinstance(binding, Mapping):
        raw = dict(binding)
    else:
        raise TypeError(f"Unsupported backend_binding type: {type(binding).__name__}")

    raw_iso = raw.get("isolation_mode")
    if raw_iso is None:
        isolation_str = "isolated_container"
    else:
        iso_val = getattr(raw_iso, "value", raw_iso)
        if not isinstance(iso_val, str):
            raise ValueError(
                f"backend_binding.isolation_mode must be a string, got {type(raw_iso).__name__}"
            )
        isolation_str = iso_val.strip()
        if isolation_str not in _VALID_ISOLATION_MODES:
            raise ValueError(f"Invalid backend_binding.isolation_mode: {raw_iso!r}")

    executable = _normalize_optional_stripped_str(
        raw.get("executable"), field_name="backend_binding.executable"
    )
    image_digest = _normalize_optional_stripped_str(
        raw.get("image_digest"), field_name="backend_binding.image_digest"
    )
    fixed_argv = _require_str_sequence(
        raw.get("fixed_argv"), field_name="backend_binding.fixed_argv", strip=False
    )
    ro_mounts = sorted(
        dict.fromkeys(
            _require_str_sequence(
                raw.get("read_only_mounts"),
                field_name="backend_binding.read_only_mounts",
                strip=True,
                reject_empty=True,
            )
        )
    )
    env_allow = sorted(
        dict.fromkeys(
            _require_str_sequence(
                raw.get("env_allowlist"),
                field_name="backend_binding.env_allowlist",
                strip=True,
                reject_empty=True,
            )
        )
    )

    raw_limits = raw.get("resource_limits")
    limits: dict[str, int | float | str] = {}
    if raw_limits is not None:
        if not isinstance(raw_limits, Mapping):
            raise ValueError("backend_binding.resource_limits must be a mapping")
        normalized_limits: dict[str, int | float | str] = {}
        for k, v in raw_limits.items():
            if not isinstance(k, str) or _has_control_chars(k) or not k.strip():
                raise ValueError(f"Invalid resource_limits key: {k!r}")
            clean_k = k.strip()
            if isinstance(v, bool):
                raise ValueError(f"resource_limits[{clean_k!r}] cannot be a boolean")
            if isinstance(v, float):
                if not math.isfinite(v):
                    raise ValueError(f"resource_limits[{clean_k!r}] must be finite")
                normalized_limits[clean_k] = v
            elif isinstance(v, int):
                normalized_limits[clean_k] = v
            elif isinstance(v, str):
                if _has_control_chars(v):
                    raise ValueError(
                        f"resource_limits[{clean_k!r}] cannot contain control characters"
                    )
                normalized_limits[clean_k] = v
            else:
                raise ValueError(
                    f"Unsupported resource_limits[{clean_k!r}] value type: {type(v).__name__}"
                )
        limits = {k: normalized_limits[k] for k in sorted(normalized_limits)}

    return {
        "isolation_mode": isolation_str,
        "executable": executable,
        "image_digest": image_digest,
        "fixed_argv": fixed_argv,
        "read_only_mounts": ro_mounts,
        "resource_limits": limits,
        "env_allowlist": env_allow,
    }


def compute_research_policy_sha(
    *,
    backend: str,
    policy: Any,
    backend_binding: Any | None = None,
    schema_version: int = 1,
) -> str:
    """Deterministically compute trusted `policy_sha` from versioned policy + backend binding.

    Machine-local filesystem overrides unrelated to execution semantics (such as
    `experiments_docs_root` or bindings for other backends) are deliberately excluded so
    `policy_sha` pins only the effective research governance policy and the selected
    backend's pinned execution binding.
    """
    if isinstance(schema_version, bool) or schema_version != 1:
        raise ValueError(f"Unsupported research policy_sha schema_version: {schema_version!r}")
    if not isinstance(backend, str):
        raise ValueError(f"Invalid research backend key: {backend!r}")
    clean_backend = backend.strip()
    if not clean_backend or not KEY_RE.match(clean_backend):
        raise ValueError(f"Invalid research backend key: {backend!r}")

    if isinstance(policy, BaseModel):
        policy_map: Mapping[str, Any] = policy.model_dump(mode="python")
    elif isinstance(policy, Mapping):
        policy_map = policy
    else:
        raise TypeError(f"Research policy must be a mapping or model, got {type(policy).__name__}")

    enabled = _require_strict_bool(
        policy_map.get("enabled"), default=False, field_name="research_policy.enabled"
    )
    raw_allowed = _require_str_sequence(
        policy_map.get("allowed_backends"),
        field_name="research_policy.allowed_backends",
        strip=True,
        reject_empty=True,
    )
    for item in raw_allowed:
        if not KEY_RE.match(item):
            raise ValueError(f"Invalid backend name in allowed_backends: {item!r}")
    allowed_backends = sorted(set(raw_allowed))

    raw_max_budget = policy_map.get("max_budget")
    if raw_max_budget is None:
        max_budget_dump: dict[str, Any] | None = None
    elif isinstance(raw_max_budget, ResearchBudget):
        max_budget_dump = raw_max_budget.model_dump(mode="json")
    else:
        max_budget_dump = ResearchBudget.model_validate(raw_max_budget).model_dump(mode="json")

    require_isolated = _require_strict_bool(
        policy_map.get("require_isolated_for_untrusted"),
        default=True,
        field_name="research_policy.require_isolated_for_untrusted",
    )
    experiments_subdir = _normalize_docs_subdir_for_policy_sha(
        policy_map.get("experiments_docs_subdir"),
        default="docs/experiments",
        field_name="experiments_docs_subdir",
    )
    adr_subdir = _normalize_docs_subdir_for_policy_sha(
        policy_map.get("adr_docs_subdir"),
        default="docs/adr",
        field_name="adr_docs_subdir",
    )

    resolved_binding = backend_binding
    if resolved_binding is None:
        bindings_map = policy_map.get("backend_bindings")
        if bindings_map is not None:
            if not isinstance(bindings_map, Mapping):
                raise ValueError("research_policy.backend_bindings must be a mapping")
            for raw_k, raw_b in bindings_map.items():
                if not isinstance(raw_k, str) or not raw_k.strip():
                    raise ValueError(f"Invalid backend_bindings key: {raw_k!r}")
                if raw_k.strip() == clean_backend:
                    resolved_binding = raw_b
                    break

    payload = {
        "schema_version": schema_version,
        "backend": clean_backend,
        "policy": {
            "enabled": enabled,
            "allowed_backends": allowed_backends,
            "max_budget": max_budget_dump,
            "require_isolated_for_untrusted": require_isolated,
            "experiments_docs_subdir": experiments_subdir,
            "adr_docs_subdir": adr_subdir,
        },
        "backend_binding": _normalize_binding_for_policy_sha(resolved_binding),
    }
    return sha256_canonical_json(payload, exclude_fields=())
