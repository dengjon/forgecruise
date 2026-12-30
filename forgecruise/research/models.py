"""Strict, non-coercing Pydantic v2 wire contracts and canonical hashers for Research."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Collection, Mapping
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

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


def _list_to_tuple(value: Any) -> Any:
    """Accept JSON/YAML lists as tuples while preserving strict rejection of non-sequences."""
    if isinstance(value, list):
        return tuple(value)
    return value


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
    backend_identity: dict[Key, Text] = Field(default_factory=dict)
    plan_commitments: dict[Key, Digest] = Field(default_factory=dict)

    @field_validator("spec_id")
    @classmethod
    def _validate_spec_id(cls, value: str) -> str:
        if not SPEC_ID_RE.match(value):
            raise ValueError(f"Invalid spec_id in ResearchRequest: {value!r}")
        return value

    @field_validator("backend_identity")
    @classmethod
    def _validate_backend_identity(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > MAX_BACKEND_IDENTITY_FIELDS:
            raise ValueError(
                f"backend_identity cannot exceed {MAX_BACKEND_IDENTITY_FIELDS} entries"
            )
        for v in value.values():
            _reject_nul_and_validate_text(v)
        return value

    @field_validator("plan_commitments")
    @classmethod
    def _validate_plan_commitments(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > MAX_PLAN_COMMITMENTS:
            raise ValueError(f"plan_commitments cannot exceed {MAX_PLAN_COMMITMENTS} entries")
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
    seed: int | None = None
    scenario_ids: Annotated[
        tuple[Key, ...],
        BeforeValidator(_list_to_tuple),
        Field(max_length=MAX_SCENARIO_IDS),
    ] = ()
    claimed_score: FiniteFloat | None = None
    state: Literal["queued", "running", "completed", "failed", "pruned", "invalid"]
    evidence_digests: Annotated[
        tuple[Digest, ...],
        BeforeValidator(_list_to_tuple),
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
        BeforeValidator(_list_to_tuple),
        Field(max_length=MAX_BUNDLE_FILES),
    ] = ()
    trials: Annotated[
        tuple[ExperimentTrial, ...],
        BeforeValidator(_list_to_tuple),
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
    exit_code: int | None = None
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


def _extract_attr_or_key(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _normalize_binding_for_policy_sha(binding: Any) -> dict[str, Any] | None:
    if binding is None:
        return None
    if isinstance(binding, BaseModel):
        raw = binding.model_dump(mode="json")
    elif isinstance(binding, Mapping):
        raw = dict(binding)
    else:
        raise TypeError(f"Unsupported backend_binding type: {type(binding).__name__}")

    isolation = raw.get("isolation_mode", "isolated_container")
    isolation_str = str(getattr(isolation, "value", isolation)).strip()
    executable = raw.get("executable")
    image_digest = raw.get("image_digest")
    fixed_argv = [str(arg) for arg in (raw.get("fixed_argv") or ())]
    ro_mounts = sorted(str(item) for item in (raw.get("read_only_mounts") or ()))
    env_allow = sorted(str(item) for item in (raw.get("env_allowlist") or ()))
    raw_limits = raw.get("resource_limits") or {}
    limits = {str(k): raw_limits[k] for k in sorted(raw_limits)}
    return {
        "isolation_mode": isolation_str,
        "executable": str(executable).strip() if executable is not None else None,
        "image_digest": str(image_digest).strip() if image_digest is not None else None,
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
    clean_backend = backend.strip()
    if not clean_backend or not KEY_RE.match(clean_backend):
        raise ValueError(f"Invalid research backend key: {backend!r}")

    if policy is None:
        raise ValueError("Research policy is required to compute policy_sha")

    enabled = bool(_extract_attr_or_key(policy, "enabled", False))
    raw_allowed = _extract_attr_or_key(policy, "allowed_backends", ()) or ()
    allowed_backends = sorted({str(item).strip() for item in raw_allowed if str(item).strip()})
    raw_max_budget = _extract_attr_or_key(policy, "max_budget", None)
    if raw_max_budget is None:
        max_budget_dump: dict[str, Any] | None = None
    elif isinstance(raw_max_budget, ResearchBudget):
        max_budget_dump = raw_max_budget.model_dump(mode="json")
    else:
        max_budget_dump = ResearchBudget.model_validate(raw_max_budget).model_dump(mode="json")

    require_isolated = bool(_extract_attr_or_key(policy, "require_isolated_for_untrusted", True))
    experiments_subdir = str(
        _extract_attr_or_key(policy, "experiments_docs_subdir", "docs/experiments")
    ).strip()
    adr_subdir = str(_extract_attr_or_key(policy, "adr_docs_subdir", "docs/adr")).strip()

    resolved_binding = backend_binding
    if resolved_binding is None:
        bindings_map = _extract_attr_or_key(policy, "backend_bindings", None)
        if isinstance(bindings_map, Mapping):
            resolved_binding = bindings_map.get(clean_backend)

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
