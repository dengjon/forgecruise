"""Policy, authentication, routing, notification, and research governance config models."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import urllib.parse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from forgecruise.config.enums import (
    _OCI_DIGEST_RE,
    _YAML_INT,
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    ConfigError,
    ResearchIsolationMode,
    RunnerKind,
    _has_control_chars,
    _normalize_optional_effort,
    _normalize_rel_prefix,
    _strip_deprecated_review_policy_keys,
    _validate_canonical_posix_abs_path,
    validate_verify_env_passthrough,
)
from forgecruise.models import (
    AllowedPathsMode,
    ControlIntentKind,
    MergeStrategy,
    ReasoningEffort,
    ReviewScopePolicy,
    SpecKind,
    TestIntegrityMode,
    validate_git_branch_name,
)
from forgecruise.research.models import KEY_RE, ResearchBudget


class _ControlAuthConfig(Protocol):
    control_policy: ControlPolicyConfig
    approval_policy: ApprovalPolicyConfig


class PrReportConfig(BaseModel):
    """Control-plane policy for autonomous Pull Request report rendering and refresh."""

    model_config = ConfigDict(extra="forbid")

    format: Literal["structured", "minimal"] = "structured"
    include_diff_summary: bool = True
    max_changed_files_listed: int = Field(default=30, ge=5, le=200)
    max_body_bytes: int = Field(default=48 * 1024, ge=4 * 1024, le=60 * 1024)
    refresh_after_convergence: bool = True
    enable_coding_notes: bool = True


class ApprovalPolicyConfig(BaseModel):
    """Declarative host-agnostic PR approval identity and bot-exclusion policy."""

    model_config = ConfigDict(extra="forbid")

    authorized_approvers: list[str] = Field(default_factory=list)
    ignore_bot_approvers: bool = Field(default=True)
    bot_accounts: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _strip_null_defaults(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            return {k: v for k, v in data.items() if not (v is None and k in cls.model_fields)}
        return data

    @field_validator("authorized_approvers", "bot_accounts")
    @classmethod
    def _validate_actor_identifiers(cls, values: list[str], info: Any) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = item.strip()
            if not cleaned:
                raise ValueError(f"{info.field_name} entries cannot be empty or whitespace-only")
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                normalized.append(cleaned)
        return normalized


class ControlPolicyConfig(BaseModel):
    """Per-action owner-host control authorization policy decoupled from PR approval."""

    model_config = ConfigDict(extra="forbid")

    boundary_approvers: list[str] = Field(default_factory=list)
    hold_operators: list[str] = Field(default_factory=list)
    profile_escalators: list[str] = Field(default_factory=list)
    research_deciders: list[str] = Field(default_factory=list)
    research_operators: list[str] = Field(default_factory=list)
    require_actor: bool = Field(default=False)

    @model_validator(mode="before")
    @classmethod
    def _strip_null_defaults(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            return {k: v for k, v in data.items() if not (v is None and k in cls.model_fields)}
        return data

    @field_validator(
        "boundary_approvers",
        "hold_operators",
        "profile_escalators",
        "research_deciders",
        "research_operators",
    )
    @classmethod
    def _validate_control_actors(cls, values: list[str], info: Any) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = item.strip()
            if not cleaned:
                raise ValueError(f"{info.field_name} entries cannot be empty or whitespace-only")
            if _has_control_chars(cleaned):
                raise ValueError(f"{info.field_name} entries cannot contain control characters")
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                normalized.append(cleaned)
        return normalized


def _expand_bot_account_forms(bot_names: Sequence[str]) -> frozenset[str]:
    """Expand bot account identifiers into lowercase bare, `<slug>[bot]`, and `app/<slug>` forms."""
    expanded: set[str] = set()
    for raw in bot_names:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip().lower()
        if not cleaned:
            continue
        expanded.add(cleaned)
        if cleaned.startswith("app/") and len(cleaned) > 4:
            slug = cleaned[4:]
            expanded.add(slug)
            if not slug.endswith("[bot]"):
                expanded.add(f"{slug}[bot]")
        elif cleaned.endswith("[bot]") and len(cleaned) > 5:
            slug = cleaned[:-5]
            expanded.add(slug)
            expanded.add(f"app/{slug}")
        else:
            expanded.add(f"{cleaned}[bot]")
    return frozenset(expanded)


def authorize_control_actor(
    config: _ControlAuthConfig,
    action: str | ControlIntentKind,
    actor: str | None,
) -> str | None:
    """Enforce per-action `ControlPolicyConfig` decoupled from `ApprovalPolicyConfig`.

    Rules:
    - Always rejects any actor matching `config.approval_policy.bot_accounts` (in bare,
      `<slug>[bot]`, or `app/<slug>` form), even if listed in a control allowlist.
    - Never reuses `config.approval_policy.authorized_approvers`.
    - When the action's allowlist is non-empty, `actor` is required and must match
      case-insensitively.
    - When the action's allowlist is empty and `require_actor=True`, fails closed.
    - When the action's allowlist is empty and `require_actor=False`, permits local operator
      execution and returns the optional normalized non-bot `actor`.
    """
    raw_action = action.value if isinstance(action, ControlIntentKind) else str(action)
    norm_action = raw_action.strip().lower().replace("-", "_")
    cp = config.control_policy
    if norm_action in {"approve_boundary", "boundary_approval", "boundary"}:
        canonical_action = "approve_boundary"
        allowlist_field = "boundary_approvers"
        allowlist = cp.boundary_approvers
    elif norm_action in {"hold", "unhold"}:
        canonical_action = norm_action
        allowlist_field = "hold_operators"
        allowlist = cp.hold_operators
    elif norm_action in {
        "set_verify_profile",
        "escalate_profile",
        "profile_escalation",
        "verify_profile",
    }:
        canonical_action = "escalate_profile"
        allowlist_field = "profile_escalators"
        allowlist = cp.profile_escalators
    elif norm_action in {"research_decide"}:
        canonical_action = "research_decide"
        allowlist_field = "research_deciders"
        allowlist = cp.research_deciders
    elif norm_action in {"research_cancel"}:
        canonical_action = "research_cancel"
        allowlist_field = "research_operators"
        allowlist = cp.research_operators
    else:
        raise ValueError(f"Unsupported control action: {action!r}")

    cleaned_actor: str | None = None
    if actor is not None:
        if not isinstance(actor, str):
            raise ValueError("Control --actor must be a string.")
        cleaned_actor = actor.strip()
        if not cleaned_actor:
            raise ValueError("Control --actor cannot be empty or whitespace-only.")
        if _has_control_chars(cleaned_actor):
            raise ValueError("Control --actor cannot contain control characters.")
        bot_forms = _expand_bot_account_forms(config.approval_policy.bot_accounts)
        actor_forms = _expand_bot_account_forms((cleaned_actor,))
        if bot_forms and (actor_forms & bot_forms):
            raise ValueError(
                f"Control actor {cleaned_actor!r} is rejected because it matches a configured "
                "approval_policy.bot_accounts entry."
            )

    normalized_allowlist = {item.strip().lower() for item in allowlist if item.strip()}
    if normalized_allowlist:
        if cleaned_actor is None:
            raise ValueError(
                f"Control action {canonical_action!r} requires --actor matching "
                f"control_policy.{allowlist_field}."
            )
        if cleaned_actor.lower() not in normalized_allowlist:
            raise ValueError(
                f"Control actor {cleaned_actor!r} is not authorized for {canonical_action!r} "
                f"(not listed in control_policy.{allowlist_field})."
            )
        return cleaned_actor

    if cp.require_actor:
        raise ValueError(
            f"Control action {canonical_action!r} denied: control_policy.require_actor is true "
            f"and control_policy.{allowlist_field} is empty."
        )
    return cleaned_actor


def _validate_research_docs_subdir(raw: str, *, field_name: str) -> str:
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
    parts = Path(cleaned).parts
    if not parts or any(part in {".", ".."} for part in parts):
        raise ValueError(f"{field_name} cannot contain '.' or '..' traversal segments: {raw!r}")
    if parts[0] in {".git", ".forgecruise"}:
        raise ValueError(
            f"{field_name} cannot target reserved metadata directory {parts[0]!r}: {raw!r}"
        )
    return cleaned


def _validate_research_ro_mount(raw: Any) -> str:
    """Validate a read-only mount entry as `<abs_host>`, `<abs_host>:<abs_dest>`, or `...:ro`."""
    if not isinstance(raw, str) or _has_control_chars(raw):
        raise ValueError("read_only_mounts entries must be strings without control characters")
    stripped = raw.strip()
    if not stripped:
        raise ValueError("read_only_mounts entries cannot be empty")
    parts = stripped.split(":")
    if len(parts) > 3:
        raise ValueError(
            f"read_only_mounts entry must be '<host>' or '<host>:<container>[:ro]': {raw!r}"
        )
    host_path = _validate_canonical_posix_abs_path(
        parts[0],
        key_name="read_only_mounts.host_path",
        forbid_system_roots=True,
        forbid_work_prefix=False,
        forbid_docker_sock=True,
        err_cls=ValueError,
    )
    if len(parts) == 1:
        return host_path
    container_path = _validate_canonical_posix_abs_path(
        parts[1],
        key_name="read_only_mounts.container_path",
        forbid_system_roots=True,
        forbid_work_prefix=True,
        forbid_docker_sock=True,
        err_cls=ValueError,
    )
    if len(parts) == 2:
        return f"{host_path}:{container_path}"
    mode = parts[2].strip().lower()
    if mode != "ro":
        raise ValueError(
            f"read_only_mounts entry must be read-only (only ':ro' is permitted): {raw!r}"
        )
    return f"{host_path}:{container_path}:ro"


class ResearchBackendBinding(BaseModel):
    """Strictly machine-local (`local.yaml`-only) execution binding for one research backend."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    isolation_mode: ResearchIsolationMode = Field(default=ResearchIsolationMode.ISOLATED_CONTAINER)
    executable: str | None = None
    image_digest: str | None = None
    fixed_argv: list[str] = Field(default_factory=list)
    read_only_mounts: list[str] = Field(default_factory=list)
    resource_limits: dict[str, int | float | str] = Field(default_factory=dict)
    env_allowlist: list[str] = Field(default_factory=list)

    @field_validator("executable")
    @classmethod
    def _validate_executable(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if _has_control_chars(cleaned):
            raise ValueError("executable cannot contain control characters")
        path = Path(cleaned)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError(
                f"executable must be an absolute path without '..' segments: {value!r}"
            )
        return cleaned

    @field_validator("image_digest")
    @classmethod
    def _validate_image_digest(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if _has_control_chars(cleaned) or any(ch.isspace() for ch in cleaned):
            raise ValueError(f"Invalid image_digest: {value!r}")
        if _OCI_DIGEST_RE.fullmatch(cleaned):
            return cleaned
        if "@" not in cleaned:
            raise ValueError(
                f"image_digest must be pinned by '@sha256:<64-hex>' or 'sha256:<64-hex>': {value!r}"
            )
        name_part, digest_part = cleaned.split("@", 1)
        if not name_part or not _OCI_DIGEST_RE.fullmatch(digest_part):
            raise ValueError(
                f"image_digest must contain a valid '@sha256:<64-hex>' digest: {value!r}"
            )
        if ".." in name_part or "//" in name_part or name_part.startswith("-"):
            raise ValueError(f"Invalid image reference in image_digest: {value!r}")
        return cleaned

    @field_validator("fixed_argv")
    @classmethod
    def _validate_fixed_argv(cls, values: list[str]) -> list[str]:
        cleaned_items: list[str] = []
        for item in values:
            if not isinstance(item, str) or _has_control_chars(item):
                raise ValueError("fixed_argv entries cannot contain control characters")
            cleaned_items.append(item)
        return cleaned_items

    @field_validator("read_only_mounts")
    @classmethod
    def _validate_read_only_mounts(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            entry = _validate_research_ro_mount(item)
            if entry not in seen:
                seen.add(entry)
                normalized.append(entry)
        return normalized

    @field_validator("env_allowlist", mode="before")
    @classmethod
    def _validate_env_allowlist(cls, values: Any) -> list[str]:
        if values is None:
            return []
        return validate_verify_env_passthrough(values, err_cls=ValueError)

    @field_validator("resource_limits", mode="before")
    @classmethod
    def _validate_resource_limits(cls, value: Any) -> dict[str, int | float | str]:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("resource_limits must be a mapping")
        cleaned: dict[str, int | float | str] = {}
        for k, v in value.items():
            if not isinstance(k, str) or _has_control_chars(k) or not k.strip():
                raise ValueError(f"Invalid resource_limits key: {k!r}")
            key = k.strip()
            if isinstance(v, bool):
                raise ValueError(f"resource_limits[{key!r}] cannot be a boolean")
            if isinstance(v, float):
                if not math.isfinite(v):
                    raise ValueError(f"resource_limits[{key!r}] must be finite (no NaN/Inf)")
                cleaned[key] = v
            elif isinstance(v, int):
                cleaned[key] = v
            elif isinstance(v, str):
                if _has_control_chars(v):
                    raise ValueError(f"resource_limits[{key!r}] cannot contain control characters")
                cleaned[key] = v
            else:
                raise ValueError(
                    f"Unsupported resource_limits[{key!r}] value type: {type(v).__name__}"
                )
        return cleaned

    @model_validator(mode="after")
    def _validate_binding_completeness(self) -> ResearchBackendBinding:
        if self.isolation_mode == ResearchIsolationMode.ISOLATED_CONTAINER:
            if not self.image_digest:
                raise ValueError(
                    "ResearchBackendBinding with isolation_mode='isolated_container' "
                    "requires a pinned image_digest"
                )
        elif not self.executable and not self.image_digest:
            raise ValueError(
                "ResearchBackendBinding requires at least one of 'executable' or 'image_digest'"
            )
        return self


class ResearchPolicyConfig(BaseModel):
    """Trust-split research governance policy (tracked rules + machine-local bindings/root)."""

    model_config = ConfigDict(extra="forbid")

    # Tracked policy fields
    enabled: bool = Field(default=False)
    allowed_backends: list[str] = Field(default_factory=list)
    max_budget: ResearchBudget | None = Field(default=None)
    require_isolated_for_untrusted: bool = Field(default=True)
    experiments_docs_subdir: str = Field(default="docs/experiments", min_length=1)
    adr_docs_subdir: str = Field(default="docs/adr", min_length=1)

    # Strictly machine-local (`local.yaml`-only) fields
    backend_bindings: dict[str, ResearchBackendBinding] = Field(default_factory=dict)
    experiments_docs_root: str | None = Field(default=None)

    @model_validator(mode="before")
    @classmethod
    def _strip_null_defaults(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            optional_nullable = {"max_budget", "experiments_docs_root"}
            return {
                k: v
                for k, v in data.items()
                if not (v is None and k in cls.model_fields and k not in optional_nullable)
            }
        return data

    @field_validator("allowed_backends")
    @classmethod
    def _validate_allowed_backends(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in values:
            cleaned = raw.strip()
            if not cleaned or not KEY_RE.match(cleaned):
                raise ValueError(f"Invalid backend name in allowed_backends: {raw!r}")
            if cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        return normalized

    @field_validator("experiments_docs_subdir", "adr_docs_subdir")
    @classmethod
    def _validate_docs_subdir(cls, value: str, info: ValidationInfo) -> str:
        return _validate_research_docs_subdir(value, field_name=info.field_name or "subdir")

    @field_validator("experiments_docs_root")
    @classmethod
    def _validate_experiments_docs_root(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if _has_control_chars(cleaned):
            raise ValueError("experiments_docs_root cannot contain control characters")
        expanded = Path(cleaned).expanduser()
        if not expanded.is_absolute():
            raise ValueError(f"experiments_docs_root must be an absolute path: {value!r}")
        if ".." in expanded.parts:
            raise ValueError(
                f"experiments_docs_root cannot contain '..' traversal segments: {value!r}"
            )
        return str(expanded)

    @field_validator("backend_bindings")
    @classmethod
    def _validate_backend_binding_keys(
        cls, value: dict[str, ResearchBackendBinding]
    ) -> dict[str, ResearchBackendBinding]:
        cleaned: dict[str, ResearchBackendBinding] = {}
        for k, binding in value.items():
            key = k.strip()
            if not key or not KEY_RE.match(key):
                raise ValueError(f"Invalid backend name in backend_bindings: {k!r}")
            cleaned[key] = binding
        return cleaned


class BoundaryPolicyConfig(BaseModel):
    """Declarative boundary governance policy for paths, test integrity, and diff budgets."""

    model_config = ConfigDict(extra="forbid")

    allowed_paths_mode: AllowedPathsMode = Field(default=AllowedPathsMode.HARD)
    test_integrity_mode: TestIntegrityMode = Field(default=TestIntegrityMode.AUDIT)
    test_paths: list[str] = Field(
        default_factory=lambda: ["tests/", "web/src/**/*.test.*", "**/*.spec.*"]
    )
    verification_control_paths: list[str] = Field(
        default_factory=lambda: [
            "**/conftest.py",
            "conftest.py",
            "pytest.ini",
            "pyproject.toml",
            "setup.cfg",
            "tox.ini",
            "vite.config.*",
            "vitest.config.*",
            "web/vite.config.*",
            "web/vitest.config.*",
            "**/testSetup.*",
            "**/setupTests.*",
        ]
    )
    max_files_warning: int = Field(default=25, ge=1, le=500)
    max_lines_warning: int = Field(default=1200, ge=50, le=50000)

    @model_validator(mode="before")
    @classmethod
    def _strip_null_defaults(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            return {k: v for k, v in data.items() if not (v is None and k in cls.model_fields)}
        return data

    @field_validator("test_paths", "verification_control_paths")
    @classmethod
    def _validate_policy_paths(cls, values: list[str]) -> list[str]:
        return [_normalize_rel_prefix(item) for item in values]


class LessonPolicyConfig(BaseModel):
    """Declarative lesson injection budget and read-only health threshold policy."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    max_injected_lessons: int = Field(default=8, ge=1, le=50)
    max_injected_bytes: int = Field(default=6144, ge=512, le=32768)
    dormant_min_runs: int = Field(default=15, ge=1, le=500)
    candidate_stale_days: int = Field(default=30, ge=1, le=365)
    high_churn_commits: int = Field(default=20, ge=1, le=1000)
    high_churn_min_repo_fraction: float = Field(default=0.0, ge=0.0, le=1.0)
    churn_window_days: int = Field(default=90, ge=1, le=3650)
    ineffective_min_injections: int = Field(default=3, ge=1, le=100)
    ineffective_recurrence_rate: float = Field(default=0.5, gt=0.0, le=1.0)
    graduation_min_injections: int = Field(default=6, ge=1, le=200)
    deprecation_observation_runs: int = Field(default=5, ge=1, le=100)

    @model_validator(mode="before")
    @classmethod
    def _strip_null_defaults(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            return {k: v for k, v in data.items() if not (v is None and k in cls.model_fields)}
        return data

    @field_validator("high_churn_min_repo_fraction", mode="before")
    @classmethod
    def _reject_bool_fraction(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("high_churn_min_repo_fraction cannot be a boolean")
        return value


def compute_boundary_policy_digest(
    protected_paths: Sequence[str],
    boundary_policy: BoundaryPolicyConfig,
) -> str:
    """Return a deterministic SHA-256 hex digest over effective boundary policy settings."""
    payload = {
        "protected_paths": sorted({_normalize_rel_prefix(item) for item in protected_paths}),
        "allowed_paths_mode": boundary_policy.allowed_paths_mode.value,
        "test_integrity_mode": boundary_policy.test_integrity_mode.value,
        "test_paths": sorted({_normalize_rel_prefix(item) for item in boundary_policy.test_paths}),
        "verification_control_paths": sorted(
            {_normalize_rel_prefix(item) for item in boundary_policy.verification_control_paths}
        ),
        "max_files_warning": boundary_policy.max_files_warning,
        "max_lines_warning": boundary_policy.max_lines_warning,
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class CouncilMemberConfig(BaseModel):
    """Single heterogeneous Council seat runner/model/effort specification."""

    model_config = ConfigDict(extra="forbid")

    runner: Literal[RunnerKind.ANTIGRAVITY, RunnerKind.CODEX]
    model: str | None = Field(default=None)
    effort: ReasoningEffort | None = Field(default=None)

    @model_validator(mode="before")
    @classmethod
    def _normalize_member_fields(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        copied = dict(data)
        if "runner" in copied and isinstance(copied["runner"], str):
            raw_runner = copied["runner"].strip().lower()
            try:
                copied["runner"] = RunnerKind(raw_runner)
            except ValueError:
                copied["runner"] = raw_runner
        if "effort" in copied:
            copied["effort"] = _normalize_optional_effort(copied["effort"])
        return copied

    @field_validator("model")
    @classmethod
    def _validate_member_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise ValueError("Council member model cannot contain ASCII control characters")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Council member model cannot be empty or whitespace-only")
        return cleaned


class CouncilPolicyConfig(BaseModel):
    """Multi-seat blind Council review policy for protected branches and Promotion PRs."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["auto", "blocking", "advisory", "off"] = Field(default="auto")
    seats: int = Field(default=3, ge=1, le=5)
    max_parallel_seats: int = Field(default=3, ge=1, le=5)
    on_protected_branches: bool = Field(default=True)
    on_promotion: bool = Field(default=True)
    auto_detect_peer_runner: bool = Field(default=True)
    unavailable_seat_policy: Literal["peer_runner", "fail_closed"] = Field(default="peer_runner")
    members: list[CouncilMemberConfig] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize_council_fields(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        copied = dict(data)
        if "mode" in copied and isinstance(copied["mode"], str):
            copied["mode"] = copied["mode"].strip().lower()
        if "unavailable_seat_policy" in copied and isinstance(
            copied["unavailable_seat_policy"], str
        ):
            copied["unavailable_seat_policy"] = copied["unavailable_seat_policy"].strip().lower()
        return copied

    @model_validator(mode="after")
    def _validate_member_count(self) -> CouncilPolicyConfig:
        if len(self.members) > self.seats:
            raise ValueError(
                f"review_policy.council.members has {len(self.members)} entries, "
                f"exceeding seats={self.seats}"
            )
        return self


class ReviewPolicyConfig(BaseModel):
    """Control-plane policy governing review scoping, skeptic adjudication, and Council."""

    model_config = ConfigDict(extra="forbid")

    scope_policy: ReviewScopePolicy = Field(default=ReviewScopePolicy.FROZEN_DELTA)
    skeptic_verifier_mode: Literal["auto", "off", "blocking_only", "all"] = Field(default="auto")
    skeptic_verifier_runner: RunnerKind | None = Field(default=None)
    skeptic_verifier_model: str | None = Field(default=None)
    skeptic_verifier_effort: ReasoningEffort | None = Field(default=None)
    council: CouncilPolicyConfig = Field(default_factory=CouncilPolicyConfig)

    @property
    def enforce_monotonic_convergence(self) -> bool:
        """Deprecated compatibility shim retained for solo.py until REFACTOR-013."""
        return True

    @property
    def max_stagnant_rounds(self) -> int:
        """Deprecated compatibility shim retained for solo.py until REFACTOR-013."""
        return 1

    @model_validator(mode="before")
    @classmethod
    def _normalize_review_policy(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            copied = _strip_deprecated_review_policy_keys(dict(data), source="review_policy")
            if "skeptic_verifier_effort" in copied:
                copied["skeptic_verifier_effort"] = _normalize_optional_effort(
                    copied["skeptic_verifier_effort"]
                )
            if "council" in copied:
                raw_council = copied["council"]
                if raw_council is None:
                    copied.pop("council")
                elif not isinstance(raw_council, (Mapping, BaseModel)):
                    raise ConfigError(
                        "Invalid configuration in review_policy: `council` must be a YAML "
                        f"mapping or null, got {type(raw_council).__name__}."
                    )
            return copied
        return data

    @field_validator("skeptic_verifier_runner")
    @classmethod
    def _validate_skeptic_runner(cls, value: RunnerKind | None) -> RunnerKind | None:
        if value == RunnerKind.ORCA:
            raise ConfigError("Invalid skeptic_verifier_runner: orca. Choose a headless runner.")
        return value

    @field_validator("skeptic_verifier_model")
    @classmethod
    def _strip_optional_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class _OrcaConfigError(ValidationError, ConfigError):
    """Keep direct Orca validation errors catchable by existing ConfigError handlers."""


class OrcaConfig(BaseModel):
    """Optional Orca ADE integration configuration for worktrees and visible coding sessions."""

    model_config = ConfigDict(extra="forbid")

    cli_bin: str | None = None
    repo_selector: str | None = None
    coding_agent: str = Field(default="antigravity", min_length=1)
    surface: Literal["chat", "terminal"] = Field(default="chat")
    setup_policy: Literal["inherit", "run", "skip"] = Field(default="skip")
    environment: str | None = None
    turn_timeout_sec: int | None = Field(default=None, ge=30, le=7200)
    poll_interval_sec: float = Field(default=2.0, ge=0.2, le=30.0)
    keep_worktree_on_needs_human: bool = Field(default=True)
    auto_register_repo: bool = Field(default=True)

    def __init__(self, /, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            errors = exc.errors()
            if not all(e["type"] == "extra_forbidden" for e in errors):
                raise
            raise _OrcaConfigError.from_exception_data(
                exc.title,
                [{"type": e["type"], "loc": e["loc"], "input": e["input"]} for e in errors],
                hide_input=True,
            ) from None

    @field_validator("coding_agent")
    @classmethod
    def _strip_coding_agent(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("coding_agent cannot be empty")
        return cleaned

    @field_validator(
        "cli_bin",
        "repo_selector",
        "environment",
    )
    @classmethod
    def _strip_optional_str(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class HostAuthConfig(BaseModel):
    """Platform-agnostic Git hosting auth and repository targeting configuration."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["github", "gitlab", "bitbucket"]
    flavor: Literal["cloud", "server"] | None = None
    api_base_url: str | None = None
    project_key: str | None = None
    repo_slug: str | None = None
    namespace: str | None = None
    bot_name: str | None = None
    bot_email: str | None = None
    token_env: str | None = None
    token_file: str | None = None
    human_token_env: str | None = None

    @field_validator(
        "api_base_url",
        "project_key",
        "repo_slug",
        "namespace",
        "bot_name",
        "bot_email",
        "token_env",
        "token_file",
        "human_token_env",
    )
    @classmethod
    def _strip_optional_str(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    def resolved_token_file(self) -> Path | None:
        """Expand user home directory on `token_file`, or return None when unset."""
        if not self.token_file:
            return None
        return Path(self.token_file).expanduser()

    def resolve_bot_token(self, env: Mapping[str, str] | None = None) -> str | None:
        """Resolve the Bot access token from `token_env` or `token_file`, or return None."""
        source = os.environ if env is None else env
        if self.token_env:
            raw_env = source.get(self.token_env, "").strip()
            if raw_env:
                return raw_env
        token_path = self.resolved_token_file()
        if token_path is not None and token_path.is_file():
            try:
                raw_file = token_path.read_text(encoding="utf-8").strip()
            except OSError:
                return None
            if raw_file:
                return raw_file
        return None

    def resolve_human_token(self, env: Mapping[str, str] | None = None) -> str | None:
        """Resolve the human approval token strictly from `human_token_env` (never Bot token)."""
        if not self.human_token_env:
            return None
        source = os.environ if env is None else env
        raw_env = source.get(self.human_token_env, "").strip()
        return raw_env or None

    def token_source_status(self, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
        """Return `(is_available, source_label)` for the Bot token without exposing secret text."""
        source = os.environ if env is None else env
        if self.token_env and source.get(self.token_env, "").strip():
            return True, f"env:{self.token_env}"
        token_path = self.resolved_token_file()
        if token_path is not None:
            if token_path.is_file():
                try:
                    has_content = bool(token_path.read_text(encoding="utf-8").strip())
                except OSError:
                    has_content = False
                if has_content:
                    return True, f"file:{token_path}"
            if self.token_env:
                return False, f"env:{self.token_env} / file:{token_path}"
            return False, f"file:{token_path}"
        if self.token_env:
            return False, f"env:{self.token_env}"
        return False, "unconfigured"

    def human_token_source_status(self, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
        """Return `(is_available, source_label)` for `human_token_env` without exposing secrets."""
        if not self.human_token_env:
            return False, "unconfigured"
        source = os.environ if env is None else env
        available = bool(source.get(self.human_token_env, "").strip())
        return available, f"env:{self.human_token_env}"


class GitHubAppConfig(BaseModel):
    """Optional GitHub App settings for auto-refreshing Bot PR credentials."""

    model_config = ConfigDict(extra="forbid")

    app_id: int = Field(ge=1)
    installation_id: int = Field(ge=1)
    private_key_path: str = Field(default="~/.config/forgecruise/bot.pem", min_length=1)
    bot_name: str = Field(default="forgecruise-bot[bot]", min_length=1)
    bot_email: str | None = None
    api_base_url: str = Field(default="https://api.github.com", min_length=1)

    def resolved_private_key_path(self, env: Mapping[str, str] | None = None) -> Path:
        """Expand user home directory on `private_key_path` (with optional env override)."""
        source = os.environ if env is None else env
        override = source.get(ENV_GITHUB_APP_PRIVATE_KEY_PATH, "").strip()
        raw_path = override or self.private_key_path
        return Path(raw_path).expanduser()

    def key_source_status(self, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
        """Return `(is_available, source_label)` describing where the Bot PEM key is sourced."""
        source = os.environ if env is None else env
        if source.get(ENV_GITHUB_APP_PRIVATE_KEY, "").strip():
            return True, f"env:{ENV_GITHUB_APP_PRIVATE_KEY}"
        if source.get(ENV_GITHUB_APP_PRIVATE_KEY_B64, "").strip():
            return True, f"env:{ENV_GITHUB_APP_PRIVATE_KEY_B64}"
        override = source.get(ENV_GITHUB_APP_PRIVATE_KEY_PATH, "").strip()
        if override:
            path = Path(override).expanduser()
            return path.is_file(), f"env:{ENV_GITHUB_APP_PRIVATE_KEY_PATH}:{path}"
        path = Path(self.private_key_path).expanduser()
        return path.is_file(), f"file:{path}"


class VerifyProfileRule(BaseModel):
    """Declarative branch-aware verification command and timeout profile."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    branches: list[str] = Field(min_length=1)
    rank: StrictInt = Field(default=0, ge=0, le=100)
    default_verify_cmd: str | None = None
    dispatch_verify_cmd: str | None = None
    converge_verify_cmd: str | None = None
    fast_verify_cmd: str | None = None
    timeout_sec: StrictInt | None = Field(default=None, ge=30, le=86400)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if _has_control_chars(value):
            raise ValueError("verify profile name cannot contain ASCII control characters")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("verify profile name cannot be empty or whitespace-only")
        return cleaned

    @field_validator("branches")
    @classmethod
    def _validate_branches(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("verify profile branches cannot be empty")
        cleaned: list[str] = []
        for item in values:
            if _has_control_chars(item):
                raise ValueError(
                    "verify profile branch pattern cannot contain ASCII control characters"
                )
            stripped = item.strip()
            if not stripped:
                raise ValueError("verify profile branch pattern cannot be empty or whitespace-only")
            cleaned.append(stripped)
        return cleaned

    @field_validator(
        "default_verify_cmd",
        "dispatch_verify_cmd",
        "converge_verify_cmd",
        "fast_verify_cmd",
    )
    @classmethod
    def _strip_optional_cmd(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("timeout_sec", mode="before")
    @classmethod
    def _normalize_timeout_sec(cls, value: Any) -> Any:
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value


class BranchPolicyRule(BaseModel):
    """Monotonic declarative per-branch governance rule (first match wins)."""

    model_config = ConfigDict(extra="forbid")

    branches: list[str] = Field(min_length=1)
    allowed_kinds: list[SpecKind] | None = None
    allow_promotion: bool = True
    require_human_approval: bool = False
    auto_merge: bool = True
    merge_strategy: MergeStrategy | None = None
    promotion_merge_strategy: MergeStrategy | None = None
    default_backport_targets: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize_null_lists(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            copied = dict(data)
            if "default_backport_targets" in copied and copied["default_backport_targets"] is None:
                copied["default_backport_targets"] = []
            return copied
        return data

    @field_validator("branches")
    @classmethod
    def _validate_branches(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("branch policy branches cannot be empty")
        cleaned: list[str] = []
        for item in values:
            if _has_control_chars(item):
                raise ValueError(
                    "branch policy branch pattern cannot contain ASCII control characters"
                )
            stripped = item.strip()
            if not stripped:
                raise ValueError("branch policy branch pattern cannot be empty or whitespace-only")
            cleaned.append(stripped)
        return cleaned

    @field_validator("allowed_kinds")
    @classmethod
    def _dedupe_allowed_kinds(cls, values: list[SpecKind] | None) -> list[SpecKind] | None:
        if values is None:
            return None
        deduped: list[SpecKind] = []
        for kind in values:
            if kind not in deduped:
                deduped.append(kind)
        return deduped

    @field_validator("default_backport_targets")
    @classmethod
    def _validate_default_backport_targets(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = validate_git_branch_name(item, field_name="default_backport_targets")
            if cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        return normalized


NOTIFICATION_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "run.needs_human",
        "run.merged",
        "run.aborted",
        "scheduler.queue_stalled",
    }
)

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost"})
_RESERVED_WEBHOOK_HEADERS: frozenset[str] = frozenset(
    {
        "content-type",
        "content-length",
        "host",
        "transfer-encoding",
        "x-forgecruise-signature-256",
    }
)
_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_env_var_name(value: str | None, *, field_name: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _ENV_VAR_NAME_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid environment variable name for {field_name}: {value!r}")
    return cleaned


def _validate_notification_events(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str) or _has_control_chars(raw):
            raise ValueError(f"Invalid notification event name: {raw!r}")
        cleaned = raw.strip()
        if cleaned not in NOTIFICATION_EVENT_TYPES:
            valid = ", ".join(sorted(NOTIFICATION_EVENT_TYPES))
            raise ValueError(
                f"Unsupported notification event {cleaned!r}; expected one of: {valid}"
            )
        if cleaned not in seen:
            seen.add(cleaned)
            normalized.append(cleaned)
    return normalized


def validate_webhook_sink_url(
    url: str,
    *,
    allow_insecure_http: bool = False,
    err_cls: type[Exception] = ValueError,
) -> str:
    """Validate an outbound notification webhook URL (HTTPS unless loopback or opt-in)."""
    if not isinstance(url, str) or not url.strip():
        raise err_cls("Webhook sink URL cannot be empty.")
    cleaned = url.strip()
    if _has_control_chars(cleaned) or any(ch.isspace() for ch in cleaned):
        raise err_cls("Webhook sink URL cannot contain whitespace or control characters.")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        raise err_cls("Invalid webhook sink URL.") from None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise err_cls("Webhook sink URL must use https:// (or http:// for explicit loopback).")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise err_cls("Webhook sink URL must not embed credentials.")
    hostname = parsed.hostname
    try:
        port = parsed.port
    except ValueError:
        raise err_cls("Webhook sink URL has an invalid port.") from None
    if not hostname or (port is not None and not (1 <= port <= 65535)):
        raise err_cls("Webhook sink URL must specify a valid host.")
    is_loopback = hostname.lower() in _LOOPBACK_HOSTS
    if scheme == "http" and not is_loopback and not allow_insecure_http:
        raise err_cls(
            "Webhook sink URL requires https:// for non-loopback hosts unless "
            "`allow_insecure_http: true` is explicitly set in `.forgecruise/local.yaml`."
        )
    return cleaned


class WebhookSinkConfig(BaseModel):
    """Machine-local outbound webhook notification sink configuration."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["webhook"] = "webhook"
    name: str | None = None
    url: str
    secret_env: str | None = None
    allow_insecure_http: bool = False
    timeout_sec: float = Field(default=10.0, ge=1.0, le=60.0)
    events: list[str] | None = None
    dedupe_window_sec: StrictInt | None = Field(default=None, ge=0, le=86400)
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("secret_env")
    @classmethod
    def _validate_secret_env(cls, value: str | None) -> str | None:
        return _validate_env_var_name(value, field_name="secret_env")

    @field_validator("events")
    @classmethod
    def _validate_events(cls, values: list[str] | None) -> list[str] | None:
        return _validate_notification_events(values)

    @field_validator("dedupe_window_sec", mode="before")
    @classmethod
    def _normalize_dedupe_window(cls, value: Any) -> Any:
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value

    @field_validator("headers")
    @classmethod
    def _validate_headers(cls, values: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for key, val in values.items():
            if not isinstance(key, str) or not isinstance(val, str):
                raise ValueError("Webhook headers must map strings to strings.")
            k = key.strip()
            if not k or _has_control_chars(k) or _has_control_chars(val) or ":" in k:
                raise ValueError(f"Invalid webhook header name or value: {key!r}")
            if k.lower() in _RESERVED_WEBHOOK_HEADERS:
                raise ValueError(f"Cannot override reserved webhook header {k!r}.")
            cleaned[k] = val
        return cleaned

    @model_validator(mode="after")
    def _validate_url(self) -> WebhookSinkConfig:
        self.url = validate_webhook_sink_url(
            self.url, allow_insecure_http=self.allow_insecure_http, err_cls=ValueError
        )
        return self


class CommandSinkConfig(BaseModel):
    """Machine-local CLI command notification sink configuration."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["command"] = "command"
    name: str | None = None
    argv: list[str] = Field(min_length=1)
    timeout_sec: float = Field(default=10.0, ge=1.0, le=60.0)
    events: list[str] | None = None
    dedupe_window_sec: StrictInt | None = Field(default=None, ge=0, le=86400)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("argv")
    @classmethod
    def _validate_argv(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("command sink argv cannot be empty.")
        for item in values:
            if not isinstance(item, str) or _has_control_chars(item):
                raise ValueError("command sink argv entries cannot contain control characters.")
        exe = values[0]
        if not exe or not Path(exe).is_absolute():
            raise ValueError(
                f"command sink argv[0] must be an absolute executable path, got {exe!r}."
            )
        return list(values)

    @field_validator("events")
    @classmethod
    def _validate_events(cls, values: list[str] | None) -> list[str] | None:
        return _validate_notification_events(values)

    @field_validator("dedupe_window_sec", mode="before")
    @classmethod
    def _normalize_dedupe_window(cls, value: Any) -> Any:
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value


class OrcaBotSinkConfig(BaseModel):
    """Machine-local Orca Bot notification sink configuration."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["orca_bot"] = "orca_bot"
    name: str | None = None
    bot_name: str = Field(min_length=1)
    item_id: str | None = None
    cli_bin: str | None = None
    environment: str | None = None
    timeout_sec: float = Field(default=15.0, ge=1.0, le=60.0)
    events: list[str] | None = None
    dedupe_window_sec: StrictInt | None = Field(default=None, ge=0, le=86400)

    @field_validator("bot_name")
    @classmethod
    def _validate_bot_name(cls, value: str) -> str:
        cleaned = value.strip().removeprefix("bot:")
        if not cleaned or _has_control_chars(cleaned) or any(ch.isspace() for ch in cleaned):
            raise ValueError(
                "orca_bot sink bot_name must be a non-empty identifier without spaces."
            )
        return cleaned

    @field_validator("name", "item_id", "cli_bin", "environment")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _has_control_chars(value):
            raise ValueError("orca_bot sink fields cannot contain control characters.")
        cleaned = value.strip()
        return cleaned or None

    @field_validator("events")
    @classmethod
    def _validate_events(cls, values: list[str] | None) -> list[str] | None:
        return _validate_notification_events(values)

    @field_validator("dedupe_window_sec", mode="before")
    @classmethod
    def _normalize_dedupe_window(cls, value: Any) -> Any:
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value


NotificationSinkConfig = Annotated[
    WebhookSinkConfig | CommandSinkConfig | OrcaBotSinkConfig,
    Field(discriminator="type"),
]


class NotificationConfig(BaseModel):
    """Strictly machine-local daemon notification configuration (`.forgecruise/local.yaml`)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    stall_threshold_sec: StrictInt = Field(default=600, ge=60, le=86400)
    dedupe_window_sec: StrictInt = Field(default=300, ge=0, le=86400)
    events: list[str] | None = None
    sinks: list[NotificationSinkConfig] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize_null_sinks(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            copied = dict(data)
            if "sinks" in copied and copied["sinks"] is None:
                copied["sinks"] = []
            return copied
        return data

    @field_validator("stall_threshold_sec", "dedupe_window_sec", mode="before")
    @classmethod
    def _normalize_ints(cls, value: Any) -> Any:
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value

    @field_validator("events")
    @classmethod
    def _validate_events(cls, values: list[str] | None) -> list[str] | None:
        return _validate_notification_events(values)


WebhookProvider = Literal["github", "gitlab", "bitbucket_server", "bitbucket_cloud"]


class WebhookTriggerConfig(BaseModel):
    """Strictly machine-local daemon signal-only webhook wakeup listener configuration."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    provider: WebhookProvider | None = None
    secret_env: str | None = None
    bind_host: str = Field(default="127.0.0.1", min_length=1)
    bind_port: StrictInt = Field(default=8788, ge=0, le=65535)
    path: str = Field(default="/webhook", min_length=1)
    debounce_sec: float = Field(default=1.0, ge=0.0, le=30.0)
    max_body_bytes: StrictInt = Field(default=262144, ge=1024, le=10 * 1024 * 1024)
    max_concurrent_requests: StrictInt = Field(default=8, ge=1, le=128)
    socket_timeout_sec: float = Field(default=5.0, ge=0.1, le=60.0)

    @field_validator("provider", mode="before")
    @classmethod
    def _normalize_provider(cls, value: Any) -> Any:
        if isinstance(value, str):
            cleaned = value.strip().lower()
            return cleaned or None
        return value

    @field_validator("secret_env")
    @classmethod
    def _validate_secret_env(cls, value: str | None) -> str | None:
        return _validate_env_var_name(value, field_name="webhook_trigger.secret_env")

    @field_validator("bind_host")
    @classmethod
    def _validate_bind_host(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned.startswith("[") and cleaned.endswith("]"):
            cleaned = cleaned[1:-1]
        if not cleaned or _has_control_chars(cleaned) or any(ch.isspace() for ch in cleaned):
            raise ValueError(f"Invalid webhook_trigger.bind_host: {value!r}")
        return cleaned

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        cleaned = value.strip()
        if (
            not cleaned.startswith("/")
            or _has_control_chars(cleaned)
            or any(ch.isspace() for ch in cleaned)
            or "?" in cleaned
            or "#" in cleaned
        ):
            raise ValueError(
                f"Invalid webhook_trigger.path {value!r}; must start with '/' without query/spaces."
            )
        return cleaned

    @field_validator("bind_port", "max_body_bytes", "max_concurrent_requests", mode="before")
    @classmethod
    def _normalize_ints(cls, value: Any) -> Any:
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value

    @model_validator(mode="after")
    def _validate_enabled_requirements(self) -> WebhookTriggerConfig:
        if self.enabled:
            if self.provider is None:
                raise ValueError(
                    "webhook_trigger.provider is required when webhook_trigger.enabled is true."
                )
            if not self.secret_env:
                raise ValueError(
                    "webhook_trigger.secret_env is required when webhook_trigger.enabled is true."
                )
        return self

    def resolve_secret(self, env: Mapping[str, str] | None = None) -> str:
        """Fail-closed lookup of runtime webhook secret from `self.secret_env`."""
        if not self.secret_env:
            raise ConfigError("webhook_trigger.secret_env is not configured.")
        source = os.environ if env is None else env
        secret = source.get(self.secret_env, "").strip()
        if not secret:
            raise ConfigError(
                f"Webhook trigger secret environment variable {self.secret_env!r} is unset or "
                "empty; refusing to start webhook listener without a valid secret."
            )
        return secret
