"""Unit tests for FEAT-083 research wire contracts, trust-split config, guards, and SQLite v9."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml
from forgecruise.config import (
    ApprovalPolicyConfig,
    ConfigError,
    ControlPolicyConfig,
    ProjectConfig,
    ResearchBackendBinding,
    ResearchIsolationMode,
    ResearchPolicyConfig,
    WorkspaceConfig,
    WorkspaceContext,
    WorkspaceMode,
    authorize_control_actor,
    load_config,
    load_workspace_project_context,
    local_overrides_path,
    project_config_path,
    project_dir_path,
    resolve_research_docs_paths,
    save_config,
    save_project_config,
    save_workspace_config,
)
from forgecruise.engine._planner_rules import promotion_members_ready
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine.reconciler import RunReconciler
from forgecruise.engine.workflow import WorkflowEngine
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    ControlIntentKind,
    ControlIntentStatus,
    NeedsHumanGate,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecFrontmatter,
    SpecKind,
    SpecStatus,
    compute_spec_sha,
)
from forgecruise.ports import ResearchBackend, ResearchLookupUncertainError
from forgecruise.projections import build_spec_views, redact_spec_view
from forgecruise.research import (
    DiscoveryTask,
    ExperimentTrial,
    FeasibilityTask,
    OptimizationTask,
    ResearchArtifact,
    ResearchArtifactBundle,
    ResearchBudget,
    ResearchContract,
    ResearchJob,
    ResearchProgress,
    ResearchRequest,
    ResearchSeedBinding,
    ResearchVerdict,
    SynthesisDecision,
    canonical_json_str,
    compute_research_bundle_sha,
    compute_research_decision_sha,
    compute_research_policy_sha,
    compute_research_request_sha,
    is_seeded_spec_admissible,
)
from forgecruise.runners.mock import MockRunner
from forgecruise.scheduler import ConcurrentScheduler
from forgecruise.specs import (
    FilesystemSpecStore,
    SpecValidationError,
    parse_spec_markdown,
    render_spec_markdown,
    validate_research_dependency_edges,
)
from forgecruise.store import LATEST_SCHEMA_VERSION, RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox
from pydantic import ValidationError

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64
DIGEST_D = "d" * 64
DIGEST_E = "e" * 64
OID_40 = "1" * 40
OID_64 = "2" * 64


def _sample_budget() -> ResearchBudget:
    return ResearchBudget(
        wall_seconds=1800,
        cpu_seconds=3600,
        gpu_seconds=0,
        tokens=250_000,
        trials=20,
        parallelism=2,
        output_bytes=32 * 1024 * 1024,
    )


def _sample_contract(
    *,
    mode: str = "C",
    question: str = "Does streaming parser reduce memory by 40%?",
) -> ResearchContract:
    task: DiscoveryTask | OptimizationTask | FeasibilityTask
    if mode == "A":
        task = DiscoveryTask(
            mode="A",
            decision_blocked="Choose between event-driven and poll architecture",
            source_set_sha=DIGEST_A,
            rubric_sha=DIGEST_B,
        )
    elif mode == "B":
        task = OptimizationTask(
            mode="B",
            metric_name="p95_latency",
            unit="ms",
            direction="minimize",
            min_effect=2.5,
            evaluation_plan_sha=DIGEST_A,
        )
    else:
        task = FeasibilityTask(
            mode="C",
            baseline_h0="Buffered JSON load allocates 512MB peak RSS",
            intervention_h1="Streaming iterator stays under 300MB peak RSS",
            falsifier="Peak RSS >= 320MB on 100MB fixture",
            evaluation_plan_sha=DIGEST_A,
        )
    return ResearchContract(
        version=1,
        question=question,
        backend="sandbox-local",
        policy_sha=DIGEST_C,
        budget=_sample_budget(),
        task=task,
        stage_two="none",
    )


def _sample_seed_binding(source_spec_id: str = "SPIKE-001") -> ResearchSeedBinding:
    return ResearchSeedBinding(
        source_spec_id=source_spec_id,
        source_attempt_id="att-run-001-e1",
        audit_sha=DIGEST_A,
        base_oid=OID_40,
        seed_patch_sha=DIGEST_B,
        evidence_sha=DIGEST_C,
    )


def _extract_logical_schema(db_path: Path) -> dict[str, dict[str, Any]]:
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        tables = [
            str(r["name"])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        result: dict[str, dict[str, Any]] = {}
        for tbl in tables:
            cols = {
                str(c["name"]): (str(c["type"]), int(c["notnull"]), c["dflt_value"], int(c["pk"]))
                for c in conn.execute(f"PRAGMA table_info({tbl})").fetchall()
            }
            idxs = sorted(
                str(r["name"])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' "
                    "AND tbl_name = ? AND name NOT LIKE 'sqlite_autoindex_%'",
                    (tbl,),
                ).fetchall()
            )
            result[tbl] = {"columns": cols, "indexes": idxs}
        return result


def _build_authentic_v8_db(db_path: Path) -> None:
    """Create an authentic v8 database (all v1..v8 tables/columns/indexes, no v9 tables)."""
    with RuntimeStore(db_path) as store:
        store.upsert_spec(
            SpecContract(
                id="FEAT-010",
                slug="legacy-v8-spec",
                title="Legacy v8 Spec",
                kind=SpecKind.FEAT,
                status=SpecStatus.READY,
                target_branch="main",
                spec_review=True,
                spec_approved=True,
                allowed_paths=["src/"],
                file_path="specs/active/FEAT-010-legacy-v8-spec/spec.md",
                body_markdown="## Goal\nKeep v8 intact.\n",
            )
        )
        store.enqueue_intent(
            kind=ControlIntentKind.HOLD,
            spec_id="FEAT-010",
            payload={"reason": "freeze"},
            request_id="req-v8-01",
            actor="alice",
        )

    # Strip v9 tables/indexes/columns cleanly to yield an authentic v8 SQLite file.
    with sqlite3.connect(str(db_path)) as raw:
        raw.execute("PRAGMA foreign_keys=OFF;")
        for tbl in (
            "research_outbox",
            "research_decisions",
            "research_budget_ledger",
            "research_trials",
            "research_attempts",
        ):
            raw.execute(f"DROP TABLE IF EXISTS {tbl}")
        # Rebuild specs_index without v9 columns (SQLite 3.35+ supports ALTER TABLE DROP COLUMN).
        for col in ("research_json", "provenance_from", "seed_binding_json"):
            raw.execute(f"ALTER TABLE specs_index DROP COLUMN {col}")
        raw.execute("PRAGMA user_version = 8;")
        raw.commit()


# ---------------------------------------------------------------------------
# 1. Strict Wire Models, Discriminator, Admissibility & Golden Hash Vectors
# ---------------------------------------------------------------------------


def test_wire_models_strict_parsing_bounds_and_golden_hash_vectors() -> None:
    # Strict non-coercing checks
    with pytest.raises(ValidationError):
        ResearchBudget.model_validate({"wall_seconds": "60"})  # str rejected for int
    with pytest.raises(ValidationError):
        ResearchBudget.model_validate({"wall_seconds": True})  # bool rejected for int
    with pytest.raises(ValidationError):
        ResearchBudget.model_validate({"wall_seconds": 0})  # Positive >= 1
    with pytest.raises(ValidationError):
        ResearchBudget.model_validate({"wall_seconds": 60, "extra_field": 1})  # extra forbid
    with pytest.raises(ValidationError):
        OptimizationTask.model_validate(
            {
                "mode": "B",
                "metric_name": "lat",
                "unit": "ms",
                "direction": "minimize",
                "min_effect": float("nan"),
                "evaluation_plan_sha": DIGEST_A,
            }
        )
    with pytest.raises(ValidationError):
        OptimizationTask.model_validate(
            {
                "mode": "B",
                "metric_name": "lat",
                "unit": "ms",
                "direction": "minimize",
                "min_effect": float("inf"),
                "evaluation_plan_sha": DIGEST_A,
            }
        )

    # Digest (64-hex) vs GitOid (40- or 64-hex)
    with pytest.raises(ValidationError):
        ResearchSeedBinding(
            source_spec_id="SPIKE-001",
            source_attempt_id="att-1",
            audit_sha=OID_40,  # 40-hex rejected for Digest
            base_oid=OID_40,
            seed_patch_sha=DIGEST_B,
            evidence_sha=DIGEST_C,
        )
    seed_64 = ResearchSeedBinding(
        source_spec_id="SPIKE-001",
        source_attempt_id="att-1",
        audit_sha=DIGEST_A,
        base_oid=OID_64,
        seed_patch_sha=DIGEST_B,
        evidence_sha=DIGEST_C,
    )
    assert seed_64.base_oid == OID_64

    # Frozen immutability
    contract_a = _sample_contract(mode="A")
    contract_b = _sample_contract(mode="B")
    contract_c = _sample_contract(mode="C")
    assert isinstance(contract_a.task, DiscoveryTask)
    assert isinstance(contract_b.task, OptimizationTask)
    assert isinstance(contract_c.task, FeasibilityTask)
    with pytest.raises(ValidationError):
        contract_c.question = "mutated"  # type: ignore[misc]

    # Collection bounds
    with pytest.raises(ValidationError):
        ExperimentTrial(
            trial_id="t-1",
            seq=1,
            state="completed",
            scenario_ids=tuple(f"s-{i}" for i in range(129)),
        )
    with pytest.raises(ValidationError):
        ResearchArtifact(path="../escape.txt", sha256=DIGEST_A, size_bytes=10)

    # ResearchVerdict & SynthesisDecision admissibility invariants
    with pytest.raises(ValidationError, match="reusable_patch"):
        ResearchVerdict(
            bundle_sha=DIGEST_A,
            audit_sha=DIGEST_B,
            finding="falsified",
            rationale="H1 failed falsifier",
            reusable_patch=True,
        )
    supported = ResearchVerdict(
        bundle_sha=DIGEST_A,
        audit_sha=DIGEST_B,
        finding="supported",
        rationale="H1 met target with 45% memory reduction",
        reusable_patch=True,
    )
    falsified = ResearchVerdict(
        bundle_sha=DIGEST_A,
        audit_sha=DIGEST_B,
        finding="falsified",
        rationale="H1 regressed RSS",
        reusable_patch=False,
    )
    inconclusive = ResearchVerdict(
        bundle_sha=DIGEST_A,
        audit_sha=DIGEST_B,
        finding="inconclusive",
        rationale="Budget exhausted",
        reusable_patch=False,
    )
    with pytest.raises(ValidationError, match="inadmissible"):
        SynthesisDecision(verdict=falsified, action="PROMOTE", proposal_sha=DIGEST_D)
    with pytest.raises(ValidationError, match="inadmissible"):
        SynthesisDecision(verdict=inconclusive, action="PROMOTE", proposal_sha=DIGEST_D)
    with pytest.raises(ValidationError, match="proposal_sha"):
        SynthesisDecision(verdict=supported, action="PROMOTE", proposal_sha=None)
    with pytest.raises(ValidationError, match="proposal_sha"):
        SynthesisDecision(verdict=falsified, action="REWRITE", proposal_sha=None)
    with pytest.raises(ValidationError, match="proposal_sha"):
        SynthesisDecision(verdict=falsified, action="DROP", proposal_sha=DIGEST_D)

    decision_promote = SynthesisDecision(
        verdict=supported, action="PROMOTE", proposal_sha=DIGEST_D, revision=1
    )
    decision_drop = SynthesisDecision(verdict=falsified, action="DROP", revision=1)
    assert decision_promote.action == "PROMOTE"
    assert decision_drop.proposal_sha is None

    # Golden cross-module canonical JSON & digest vectors
    request = ResearchRequest(
        project_id="demo",
        spec_id="SPIKE-001",
        run_id="run-001",
        attempt_id="att-run-001-e1",
        epoch=1,
        spec_sha=DIGEST_A,
        base_oid=OID_40,
        input_manifest_sha=DIGEST_B,
        effective_budget=_sample_budget(),
        contract=contract_c,
        backend_identity={"name": "sandbox-local", "isolation_mode": "isolated_container"},
        plan_commitments={"evaluation_plan_sha": DIGEST_A},
    )
    expected_req_json = json.dumps(
        request.model_dump(mode="json"),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    assert canonical_json_str(request) == expected_req_json
    assert (
        compute_research_request_sha(request)
        == hashlib.sha256(expected_req_json.encode("utf-8")).hexdigest()
    )

    bundle = ResearchArtifactBundle(
        request_sha=compute_research_request_sha(request),
        journal_sha=DIGEST_D,
        final_seq=2,
        files=(
            ResearchArtifact(
                path="report.md",
                sha256=DIGEST_E,
                size_bytes=512,
                media_type="text/markdown",
                role="report",
            ),
        ),
        trials=(
            ExperimentTrial(
                trial_id="trial-1",
                seq=1,
                seed=42,
                scenario_ids=("bench-1",),
                claimed_score=240.5,
                state="completed",
                evidence_digests=(DIGEST_E,),
            ),
        ),
        report_sha=DIGEST_E,
        finalist_patch_sha=DIGEST_B,
    )
    assert len(compute_research_bundle_sha(bundle)) == 64
    assert len(compute_research_decision_sha(decision_promote)) == 64

    # compute_research_policy_sha determinism & local-only root exclusion
    binding_a = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.ISOLATED_CONTAINER,
        image_digest=f"ghcr.io/example/research@sha256:{DIGEST_A}",
        fixed_argv=["--mode", "strict"],
    )
    binding_other = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable="/usr/local/bin/other-runner",
    )
    pol1 = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["sandbox-local", "other"],
        max_budget=_sample_budget(),
        experiments_docs_root="/tmp/docs-a",
        backend_bindings={"sandbox-local": binding_a, "other": binding_other},
    )
    pol2 = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["other", "sandbox-local"],  # order-insensitive
        max_budget=_sample_budget(),
        experiments_docs_root="/tmp/docs-b",  # excluded from policy_sha
        backend_bindings={"sandbox-local": binding_a},  # unrelated backend excluded
    )
    sha1 = compute_research_policy_sha(backend="sandbox-local", policy=pol1)
    sha2 = compute_research_policy_sha(backend="sandbox-local", policy=pol2)
    assert sha1 == sha2

    # Mutating selected binding or max_budget MUST change policy_sha
    pol3 = pol1.model_copy(
        update={
            "backend_bindings": {
                "sandbox-local": binding_a.model_copy(
                    update={"image_digest": f"ghcr.io/example/research@sha256:{DIGEST_B}"}
                )
            }
        }
    )
    assert compute_research_policy_sha(backend="sandbox-local", policy=pol3) != sha1


# ---------------------------------------------------------------------------
# 2. SpecFrontmatter Golden Legacy SHA, Validation, YAML Round-Trip & Redaction
# ---------------------------------------------------------------------------


def test_spec_frontmatter_legacy_sha_parity_validation_and_redaction(tmp_path: Path) -> None:
    # 1. Golden legacy SpecFrontmatter dump & SHA invariance when new fields are unset
    legacy = SpecContract(
        id="FEAT-100",
        slug="legacy-parity",
        title="Legacy Parity",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=True,
        spec_approved=True,
        allowed_paths=["forgecruise/"],
        body_markdown="## Goal\nPreserve digest.\n",
    )
    dumped_fm = legacy.to_frontmatter().model_dump(mode="json")
    assert "research" not in dumped_fm
    assert "provenance_from" not in dumped_fm
    assert "seed_binding" not in dumped_fm
    assert (
        compute_spec_sha(legacy)
        == hashlib.sha256(
            json.dumps(
                {
                    "frontmatter": legacy.to_frontmatter().model_dump(
                        mode="json",
                        exclude={
                            "fast_verify_cmd",
                            "coding_model",
                            "coding_effort",
                            "review_model",
                            "review_effort",
                            "backport_of",
                            "merge_after",
                            "backport_targets",
                        },
                    ),
                    "body": "## Goal\nPreserve digest.",
                },
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
    )

    # 2. Research contract only allowed on SPIKE with spec_review: true
    with pytest.raises(ValidationError, match="spike"):
        SpecFrontmatter(
            id="FEAT-101",
            title="Invalid research feat",
            kind=SpecKind.FEAT,
            spec_review=True,
            research=_sample_contract(),
        )
    with pytest.raises(ValidationError, match="spec_review"):
        SpecFrontmatter(
            id="SPIKE-001",
            title="Missing review gate",
            kind=SpecKind.SPIKE,
            spec_review=False,
            research=_sample_contract(),
        )
    valid_research = SpecContract(
        id="SPIKE-001",
        slug="stream-bench",
        title="Stream parser feasibility",
        kind=SpecKind.SPIKE,
        status=SpecStatus.READY,
        spec_review=True,
        spec_approved=True,
        research=_sample_contract(),
        body_markdown="## Goal\nEvaluate streaming parser.\n",
    )

    # 3. seed_binding requires non-SPIKE, matching provenance_from, non-empty allowed_paths,
    #    AND explicit spec_review: true (even for FIX/PERF/REFACTOR!)
    seed = _sample_seed_binding("SPIKE-001")
    with pytest.raises(ValidationError, match="non-spike"):
        SpecFrontmatter(
            id="SPIKE-002",
            title="Bad spike seed",
            kind=SpecKind.SPIKE,
            spec_review=True,
            provenance_from="SPIKE-001",
            allowed_paths=["src/"],
            seed_binding=seed,
        )
    with pytest.raises(ValidationError, match="provenance_from"):
        SpecFrontmatter(
            id="FEAT-102",
            title="Mismatched provenance",
            kind=SpecKind.FEAT,
            spec_review=True,
            provenance_from="SPIKE-999",
            allowed_paths=["src/"],
            seed_binding=seed,
        )
    with pytest.raises(ValidationError, match="allowed_paths"):
        SpecFrontmatter(
            id="FEAT-103",
            title="Missing allowed paths",
            kind=SpecKind.FEAT,
            spec_review=True,
            provenance_from="SPIKE-001",
            allowed_paths=[],
            seed_binding=seed,
        )
    # FIX with omitted or false spec_review fails closed!
    with pytest.raises(ValidationError, match="spec_review"):
        SpecFrontmatter(
            id="FIX-104",
            title="Fix with seed missing spec_review",
            kind=SpecKind.FIX,
            provenance_from="SPIKE-001",
            allowed_paths=["src/"],
            seed_binding=seed,
        )
    with pytest.raises(ValidationError, match="spec_review"):
        SpecFrontmatter(
            id="PERF-105",
            title="Perf with seed explicit false",
            kind=SpecKind.PERF,
            spec_review=False,
            provenance_from="SPIKE-001",
            allowed_paths=["src/"],
            seed_binding=seed,
        )

    valid_seeded = SpecContract(
        id="FIX-106",
        slug="adopt-streaming",
        title="Adopt streaming parser",
        kind=SpecKind.FIX,
        status=SpecStatus.READY,
        spec_review=True,
        spec_approved=True,
        provenance_from="SPIKE-001",
        allowed_paths=["src/parser.py"],
        seed_binding=seed,
        body_markdown="## Goal\nImplement validated seed.\n",
    )
    # seed_binding is cryptographically bound into compute_spec_sha()
    altered_seed = valid_seeded.model_copy(
        update={"seed_binding": seed.model_copy(update={"seed_patch_sha": DIGEST_E})}
    )
    assert compute_spec_sha(valid_seeded) != compute_spec_sha(altered_seed)

    # 4. YAML round-trip in specs.py
    for spec in (valid_research, valid_seeded):
        rendered = render_spec_markdown(spec)
        reparsed = parse_spec_markdown(rendered, slug=spec.slug)
        assert reparsed.research == spec.research
        assert reparsed.provenance_from == spec.provenance_from
        assert reparsed.seed_binding == spec.seed_binding
        assert compute_spec_sha(reparsed) == compute_spec_sha(spec)

    # 5. Reject production depends_on targeting a research-enabled SPIKE + reject conversion
    bad_dep = SpecContract(
        id="FEAT-200",
        slug="bad-dep",
        title="Bad dep on research",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        depends_on=["SPIKE-001"],
        body_markdown="## Goal\nBad dep.\n",
    )
    edge_errors = validate_research_dependency_edges([valid_research, bad_dep])
    assert any("FEAT-200" in err and "SPIKE-001" in err for err in edge_errors)

    spec_store = FilesystemSpecStore(tmp_path / "specs", repo_root=tmp_path)
    spec_store.save_spec(valid_research)
    spec_store.save_spec(bad_dep)
    assert any("SPIKE-001" in err for err in spec_store.check_spec("FEAT-200"))
    with pytest.raises(SpecValidationError, match="research-enabled SPIKE"):
        spec_store.prepare_conversion("SPIKE-001", to_kind=SpecKind.FEAT)

    # 6. Projections secret redaction across research contract text fields
    secret_a = "ghp_1234567890abcdef1234567890"
    secret_b = "Bearer supersecrettoken999"
    secret_c = "sk-proj-abcdefghijklmnopqrstuvwxyz1234"
    secret_research = valid_research.model_copy(
        update={
            "research": ResearchContract(
                version=1,
                question=f"Does token {secret_a} work?",
                backend="sandbox-local",
                policy_sha=DIGEST_C,
                budget=_sample_budget(),
                task=FeasibilityTask(
                    mode="C",
                    baseline_h0=f"Header {secret_b} baseline",
                    intervention_h1=f"Key {secret_c} intervention",
                    falsifier=f"Leaks {secret_a}",
                    evaluation_plan_sha=DIGEST_A,
                ),
            )
        }
    )
    with RuntimeStore(tmp_path / "runtime.db") as store:
        store.sync_specs([secret_research])
        views = build_spec_views(store, [secret_research])
        redacted = redact_spec_view(views[0])
        assert redacted.research is not None
        assert secret_a not in redacted.research.question
        assert "[REDACTED]" in redacted.research.question
        assert isinstance(redacted.research.task, FeasibilityTask)
        assert secret_b not in redacted.research.task.baseline_h0
        assert secret_c not in redacted.research.task.intervention_h1
        assert secret_a not in redacted.research.task.falsifier

        # DiscoveryTask.decision_blocked redaction too
        disc_spec = valid_research.model_copy(
            update={
                "id": "SPIKE-009",
                "research": ResearchContract(
                    version=1,
                    question="Discovery question",
                    backend="sandbox-local",
                    policy_sha=DIGEST_C,
                    budget=_sample_budget(),
                    task=DiscoveryTask(
                        mode="A",
                        decision_blocked=f"Blocked by {secret_a}",
                        source_set_sha=DIGEST_A,
                        rubric_sha=DIGEST_B,
                    ),
                ),
            }
        )
        disc_redacted = redact_spec_view(build_spec_views(store, [disc_spec])[0])
        assert disc_redacted.research is not None
        assert isinstance(disc_redacted.research.task, DiscoveryTask)
        assert secret_a not in disc_redacted.research.task.decision_blocked
        assert "[REDACTED]" in disc_redacted.research.task.decision_blocked


# ---------------------------------------------------------------------------
# 3. Mandatory Named Test: Literal v8 -> v9 Migration & mode=ro Fallback
# ---------------------------------------------------------------------------


def test_v8_to_v9_research_schema_migration_and_ro_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert LATEST_SCHEMA_VERSION == 9
    v8_path = tmp_path / "authentic_v8.db"
    fresh_v9_path = tmp_path / "fresh_v9.db"
    _build_authentic_v8_db(v8_path)
    with RuntimeStore(fresh_v9_path) as fresh:
        assert fresh.schema_version() == 9

    # 1. mode=ro on v8 DB performs zero writes, does not migrate, and degrades gracefully.
    writes: list[int] = []
    disallowed = {
        sqlite3.SQLITE_INSERT,
        sqlite3.SQLITE_UPDATE,
        sqlite3.SQLITE_DELETE,
        sqlite3.SQLITE_CREATE_TABLE,
        sqlite3.SQLITE_ALTER_TABLE,
        sqlite3.SQLITE_CREATE_INDEX,
    }
    with RuntimeStore(v8_path, read_only=True) as ro:

        def _auth(action: int, *_args: Any) -> int:
            if action in disallowed:
                writes.append(action)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        ro._conn.set_authorizer(_auth)  # noqa: SLF001
        assert ro.schema_version() == 8
        spec_ro = ro.get_indexed_spec("FEAT-010")
        assert spec_ro is not None
        assert spec_ro.research is None
        assert spec_ro.provenance_from is None
        assert spec_ro.seed_binding is None
        assert ro.get_research_attempt("att-missing") is None
        assert ro.get_active_research_attempt("demo", "SPIKE-001") is None
        assert ro.list_research_attempts() == []
        assert ro.list_research_budget_entries("att-missing") == []
    assert writes == []
    with sqlite3.connect(str(v8_path)) as verify_v8:
        assert int(verify_v8.execute("PRAGMA user_version;").fetchone()[0]) == 8

    # 2. Writer upgrades v8 -> v9, preserves v8 data, and matches fresh v9 logical schema.
    with RuntimeStore(v8_path) as upgraded:
        assert upgraded.schema_version() == 9
        preserved = upgraded.get_indexed_spec("FEAT-010")
        assert preserved is not None and preserved.title == "Legacy v8 Spec"
        pending = upgraded.list_pending_intents()
        assert len(pending) == 1 and pending[0].request_id == "req-v8-01"
    assert _extract_logical_schema(v8_path) == _extract_logical_schema(fresh_v9_path)

    # 3. Future schema v10 (> LATEST_SCHEMA_VERSION) fails closed.
    v10_path = tmp_path / "future_v10.db"
    with RuntimeStore(v10_path):
        pass
    with sqlite3.connect(str(v10_path)) as raw:
        raw.execute(f"PRAGMA user_version = {LATEST_SCHEMA_VERSION + 1};")
        raw.commit()
    with pytest.raises(sqlite3.DatabaseError, match=f"v{LATEST_SCHEMA_VERSION + 1}"):
        RuntimeStore(v10_path)

    # 4. Partial DDL failure rolls back cleanly without bumping user_version.
    partial_v8 = tmp_path / "partial_v8.db"
    _build_authentic_v8_db(partial_v8)
    pre_schema = _extract_logical_schema(partial_v8)
    orig_verify_v9 = RuntimeStore._verify_v9_schema

    def _boom_verify(self: RuntimeStore, ver: int) -> None:
        if self.db_path == partial_v8:
            raise sqlite3.DatabaseError("simulated v9 postcondition failure")
        orig_verify_v9(self, ver)

    monkeypatch.setattr(RuntimeStore, "_verify_v9_schema", _boom_verify)
    with pytest.raises(sqlite3.DatabaseError, match="simulated v9 postcondition failure"):
        RuntimeStore(partial_v8)
    monkeypatch.setattr(RuntimeStore, "_verify_v9_schema", orig_verify_v9)
    assert _extract_logical_schema(partial_v8) == pre_schema
    with sqlite3.connect(str(partial_v8)) as verify_partial:
        assert int(verify_partial.execute("PRAGMA user_version;").fetchone()[0]) == 8

    # 5. Corrupt v9 DB missing table or index is rejected on open.
    for drop_sql, expected_frag in (
        ("DROP TABLE research_outbox", "research_outbox"),
        ("DROP INDEX idx_research_attempts_live_spec", "idx_research_attempts_live_spec"),
        (
            "DROP INDEX idx_research_outbox_canonical_target",
            "idx_research_outbox_canonical_target",
        ),
        ("DROP INDEX idx_research_outbox_reserved_spec_id", "idx_research_outbox_reserved_spec_id"),
    ):
        corrupt = tmp_path / f"corrupt_{expected_frag}.db"
        with RuntimeStore(corrupt):
            pass
        with sqlite3.connect(str(corrupt)) as raw:
            raw.execute(drop_sql)
            raw.commit()
        with pytest.raises(sqlite3.DatabaseError, match=expected_frag):
            RuntimeStore(corrupt)


# ---------------------------------------------------------------------------
# 4. Research Ledger Atomic Claims, Prelaunch CAS, Constraints & Hardening
# ---------------------------------------------------------------------------


def _research_claim_args() -> dict[str, Any]:
    return dict(
        project_id="demo",
        spec_id="SPIKE-050",
        spec_sha=DIGEST_A,
        base_oid=OID_40,
        policy_sha=DIGEST_C,
        backend="sandbox-local",
        budget=_sample_budget(),
        branch_name="fc/SPIKE-050-bench",
        target_branch="main",
    )


@pytest.mark.parametrize("gate", list(NeedsHumanGate))
def test_claims_preserve_unresolved_gates(
    runtime_store: RuntimeStore, gate: NeedsHumanGate
) -> None:
    args = _research_claim_args()
    paused = runtime_store.create_run(
        RunRecord(
            id="run-001",
            spec_id=args["spec_id"],
            phase=RunPhase.NEEDS_HUMAN,
            needs_human_gate=gate,
            branch_name=args["branch_name"],
            target_branch="main",
        )
    )
    assert runtime_store.claim_research_attempt(**args) is None
    if gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED:
        # No indexed contract or live attempt to protect the pause.
        for gates in (None, {gate}):
            assert (
                runtime_store.claim_and_create_run(
                    spec_id=paused.spec_id,
                    phase=RunPhase.CODING,
                    branch_name=paused.branch_name,
                    target_branch="main",
                    max_autofix_rounds=2,
                    allow_resumable_needs_human=True,
                    resumable_gates=gates,
                )
                is None
            )
    assert runtime_store.list_runs() == [paused]


@pytest.mark.parametrize(
    ("field", "value"),
    [("backend", "   "), ("spec_sha", OID_40), ("policy_sha", "z" * 64), ("base_oid", "a" * 41)],
)
def test_invalid_research_claim_has_no_side_effects(
    runtime_store: RuntimeStore, field: str, value: str
) -> None:
    args = _research_claim_args()
    with pytest.raises(ValueError, match=field):
        runtime_store.claim_research_attempt(**{**args, field: value})
    assert runtime_store.list_runs() == []
    claimed = runtime_store.claim_research_attempt(**args)
    assert claimed is not None and claimed[1].epoch == 1


def test_research_ledger_claims_prelaunch_constraints_and_reclaim_protection(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "runtime.db"
    research_spec = SpecContract(
        id="SPIKE-050",
        slug="bench-mem",
        title="Memory bench",
        kind=SpecKind.SPIKE,
        status=SpecStatus.READY,
        spec_review=True,
        spec_approved=True,
        research=_sample_contract(),
        body_markdown="## Goal\nBenchmark.\n",
    )
    seeded_spec = SpecContract(
        id="FIX-051",
        slug="apply-seed",
        title="Apply seed",
        kind=SpecKind.FIX,
        status=SpecStatus.READY,
        spec_review=True,
        spec_approved=True,
        provenance_from="SPIKE-050",
        allowed_paths=["src/"],
        seed_binding=_sample_seed_binding("SPIKE-050"),
        body_markdown="## Goal\nApply seed.\n",
    )

    with RuntimeStore(db_path) as store:
        # specs_index round-trip & change detection
        store.sync_specs([research_spec, seeded_spec])
        loaded_research = store.get_indexed_spec("SPIKE-050")
        loaded_seeded = store.get_indexed_spec("FIX-051")
        assert loaded_research is not None and loaded_research.research == research_spec.research
        assert loaded_seeded is not None and loaded_seeded.seed_binding == seeded_spec.seed_binding
        assert loaded_seeded.provenance_from == "SPIKE-050"

        # claim_and_create_run refuses research-enabled Spec indexed in specs_index
        assert (
            store.claim_and_create_run(
                spec_id="SPIKE-050",
                phase=RunPhase.CODING,
                branch_name="fc/SPIKE-050-bench-mem",
                target_branch="main",
                max_autofix_rounds=2,
            )
            is None
        )

        # Atomic claim_research_attempt creates RunPhase.RESEARCHING, staging attempt & budget
        claimed = store.claim_research_attempt(
            project_id="proj-a",
            spec_id="SPIKE-050",
            spec_sha=compute_spec_sha(research_spec),
            base_oid=OID_40,
            policy_sha=DIGEST_C,
            backend="sandbox-local",
            budget=_sample_budget(),
            branch_name="fc/SPIKE-050-bench-mem",
            target_branch="main",
            lease_ttl_sec=-10,  # Intentionally expired lease to test reclaim immunity!
        )
        assert claimed is not None
        run, attempt = claimed
        assert run.phase == RunPhase.RESEARCHING
        assert run.phase.is_transient is True
        assert attempt.epoch == 1
        assert attempt.substate == "staging"
        assert attempt.request_sha is None
        budget_rows = store.list_research_budget_entries(attempt.attempt_id)
        assert len(budget_rows) == 1
        assert budget_rows[0]["settlement_id"] == "reserve:0"
        assert budget_rows[0]["wall_seconds"] == 1800

        # Duplicate live claim for same (project_id, spec_id) is blocked
        assert (
            store.claim_research_attempt(
                project_id="proj-a",
                spec_id="SPIKE-050",
                spec_sha=compute_spec_sha(research_spec),
                base_oid=OID_40,
                policy_sha=DIGEST_C,
                backend="sandbox-local",
                budget=_sample_budget(),
                branch_name="fc/SPIKE-050-bench-mem",
                target_branch="main",
            )
            is None
        )

        # claim_and_create_run NEVER reclaims/aborts an active RESEARCHING run even if lease expired
        assert (
            store.claim_and_create_run(
                spec_id="SPIKE-050",
                phase=RunPhase.CODING,
                branch_name="fc/SPIKE-050-bench-mem",
                target_branch="main",
                max_autofix_rounds=2,
            )
            is None
        )
        still_researching = store.get_run(run.id)
        assert still_researching is not None and still_researching.phase == RunPhase.RESEARCHING

        # Fenced finalize_research_prelaunch: wrong epoch rejected, matching epoch succeeds once
        assert (
            store.finalize_research_prelaunch(attempt.attempt_id, 99, request_sha=DIGEST_D) is None
        )
        launched = store.finalize_research_prelaunch(
            attempt.attempt_id, attempt.epoch, request_sha=DIGEST_D, job_handle="job-123"
        )
        assert launched is not None
        assert launched.substate == "launching"
        assert launched.request_sha == DIGEST_D
        assert launched.job_handle == "job-123"
        # Second prelaunch CAS fails closed
        assert (
            store.finalize_research_prelaunch(
                attempt.attempt_id, attempt.epoch, request_sha=DIGEST_E
            )
            is None
        )

        # Verify SQLite unique destination reservation constraints on research_outbox & trials
        with store._write_tx():  # noqa: SLF001
            store._conn.execute(  # noqa: SLF001
                """
                INSERT INTO research_decisions (
                    attempt_id, revision, decision_sha, action, verdict_json, status, created_at
                ) VALUES (?, 1, ?, 'PROMOTE', '{}', 'pending', '2026-12-30T12:00:00Z')
                """,
                (attempt.attempt_id, DIGEST_A),
            )
            store._conn.execute(  # noqa: SLF001
                """
                INSERT INTO research_decisions (
                    attempt_id, revision, decision_sha, action, verdict_json, status, created_at
                ) VALUES (?, 2, ?, 'PROMOTE', '{}', 'pending', '2026-12-30T12:01:00Z')
                """,
                (attempt.attempt_id, DIGEST_B),
            )
            store._conn.execute(  # noqa: SLF001
                """
                INSERT INTO research_outbox (
                    decision_sha, effect_key, effect_kind, spec_id,
                    canonical_target, reserved_spec_id, status, created_at
                ) VALUES (?, 'doc-1', 'write_doc', 'SPIKE-050',
                          'docs/experiments/SPIKE-050.md', 'FEAT-900', 'pending',
                          '2026-12-30T12:00:00Z')
                """,
                (DIGEST_A,),
            )

        with pytest.raises(sqlite3.IntegrityError), store._write_tx():  # noqa: SLF001
            store._conn.execute(  # noqa: SLF001
                """
                    INSERT INTO research_outbox (
                        decision_sha, effect_key, effect_kind, spec_id,
                        canonical_target, reserved_spec_id, status, created_at
                    ) VALUES (?, 'doc-1', 'write_doc', 'SPIKE-050',
                              'docs/experiments/SPIKE-050.md', 'FEAT-901', 'pending',
                              '2026-12-30T12:01:00Z')
                    """,
                (DIGEST_B,),
            )
        with pytest.raises(sqlite3.IntegrityError), store._write_tx():  # noqa: SLF001
            store._conn.execute(  # noqa: SLF001
                """
                    INSERT INTO research_outbox (
                        decision_sha, effect_key, effect_kind, spec_id,
                        canonical_target, reserved_spec_id, status, created_at
                    ) VALUES (?, 'spec-1', 'create_spec', 'SPIKE-050',
                              'docs/experiments/SPIKE-050-alt.md', 'FEAT-900', 'pending',
                              '2026-12-30T12:01:00Z')
                    """,
                (DIGEST_B,),
            )

        # claim_and_create_run refuses to start ordinary coding on RESEARCH_CLOSED Spec
        store.create_run(
            RunRecord(
                id="run-999",
                spec_id="SPIKE-099",
                phase=RunPhase.RESEARCH_CLOSED,
                branch_name="fc/SPIKE-099-done",
                target_branch="main",
            )
        )
        assert (
            store.claim_and_create_run(
                spec_id="SPIKE-099",
                phase=RunPhase.CODING,
                branch_name="fc/SPIKE-099-done",
                target_branch="main",
                max_autofix_rounds=2,
            )
            is None
        )


# ---------------------------------------------------------------------------
# 5. Interim Fail-Closed Guards, Seed Predicate & ResearchBackend Protocol
# ---------------------------------------------------------------------------


def test_interim_fail_closed_guards_and_research_backend_protocol(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    store = RuntimeStore(temp_repo / ".forgecruise" / "state" / "runtime.db")
    try:
        research_spec = SpecContract(
            id="SPIKE-010",
            slug="explore-cache",
            title="Explore cache",
            kind=SpecKind.SPIKE,
            status=SpecStatus.READY,
            target_branch="main",
            spec_review=True,
            spec_approved=True,
            research=_sample_contract(),
            body_markdown="## Goal\nExplore cache.\n",
        )
        seeded_spec = SpecContract(
            id="FEAT-011",
            slug="seeded-delivery",
            title="Seeded delivery",
            kind=SpecKind.FEAT,
            status=SpecStatus.READY,
            target_branch="main",
            spec_review=True,
            spec_approved=True,
            provenance_from="SPIKE-010",
            allowed_paths=["src/"],
            seed_binding=_sample_seed_binding("SPIKE-010"),
            body_markdown="## Goal\nDeliver seed.\n",
        )
        spec_store.save_spec(research_spec)
        spec_store.save_spec(seeded_spec)

        assert is_seeded_spec_admissible(seeded_spec, store, project_id="demo") is False

        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=GitWorktreeSandbox(
                temp_repo,
                worktrees_root=temp_repo / ".forgecruise" / "state" / "worktrees",
                protected_paths=cfg.protected_paths,
                boundary_policy=cfg.boundary_policy,
            ),
            runner=MockRunner(),
            host=LocalGitAdapter(temp_repo, temp_repo / ".forgecruise" / "state" / "local_host.db"),
        )

        # Planner & engine claim refuse both research SPIKE and seeded delivery Spec
        assert engine.inspect_pending_work() == []
        selected, _deferred = engine.select_dispatchable_specs(max_slots=4)
        assert selected == []
        assert engine.claim_spec_run(research_spec) is None
        assert engine.claim_spec_run(seeded_spec) is None

        # Scheduler marks RESEARCH_DECIDE and RESEARCH_CANCEL failed with explicit message
        decide_intent = store.enqueue_intent(
            kind=ControlIntentKind.RESEARCH_DECIDE,
            spec_id="SPIKE-010",
            payload={"action": "DROP"},
        )
        cancel_intent = store.enqueue_intent(
            kind=ControlIntentKind.RESEARCH_CANCEL,
            spec_id="SPIKE-010",
            payload={},
        )
        scheduler = ConcurrentScheduler(engine, interval=0.05)
        summary = scheduler.run_forever(max_cycles=1)
        assert summary.intents_failed == 2
        got_decide = store.get_intent(decide_intent.id)
        got_cancel = store.get_intent(cancel_intent.id)
        assert got_decide is not None and got_decide.status == ControlIntentStatus.FAILED
        assert "research lane not yet active" in (got_decide.error or "").lower()
        assert got_cancel is not None and got_cancel.status == ControlIntentStatus.FAILED
        assert "research lane not yet active" in (got_cancel.error or "").lower()
    finally:
        store.close()

    # ResearchBackend @runtime_checkable protocol + ResearchLookupUncertainError
    class _StubResearchBackend:
        def ensure_started(self, request: ResearchRequest) -> ResearchJob:
            return ResearchJob(
                attempt_id=request.attempt_id,
                backend=request.contract.backend,
                job_handle="h-1",
                request_sha=compute_research_request_sha(request),
                state="running",
            )

        def lookup(self, attempt_id: str, *, request_sha: str | None = None) -> ResearchJob | None:
            _ = request_sha
            if attempt_id == "uncertain":
                raise ResearchLookupUncertainError("timeout")
            return None

        def events(
            self, job_handle: str, *, after_seq: int = 0
        ) -> Sequence[ResearchProgress | ExperimentTrial]:
            _ = (job_handle, after_seq)
            return ()

        def status(self, job_handle: str) -> ResearchJob:
            return ResearchJob(
                attempt_id="att-1",
                backend="stub",
                job_handle=job_handle,
                request_sha=DIGEST_A,
                state="succeeded",
            )

        def collect(self, job_handle: str) -> ResearchArtifactBundle:
            _ = job_handle
            return ResearchArtifactBundle(
                request_sha=DIGEST_A,
                journal_sha=DIGEST_B,
                final_seq=0,
                report_sha=DIGEST_C,
            )

        def cancel(self, job_handle: str, *, reason: str = "") -> ResearchJob:
            _ = reason
            return ResearchJob(
                attempt_id="att-1",
                backend="stub",
                job_handle=job_handle,
                request_sha=DIGEST_A,
                state="cancelled",
            )

    stub = _StubResearchBackend()
    assert isinstance(stub, ResearchBackend)
    assert stub.lookup("confirmed-absent") is None
    with pytest.raises(ResearchLookupUncertainError):
        stub.lookup("uncertain")


# ---------------------------------------------------------------------------
# 6. Trust-Split ResearchPolicyConfig, Research Actors & External Docs Root
# ---------------------------------------------------------------------------


def test_research_policy_trust_split_actor_auth_and_docs_root_resolution(
    tmp_path: Path,
    temp_repo: Path,
) -> None:
    # 1. Tracked config rejects backend_bindings & experiments_docs_root; local.yaml allows them
    repo = tmp_path / "single-research"
    repo.mkdir()
    cfg_file = repo / ".forgecruise" / "config.yaml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    for forbidden_key, forbidden_val in (
        (
            "backend_bindings",
            {
                "sandbox-local": {
                    "isolation_mode": "isolated_container",
                    "image_digest": f"ghcr.io/org/r@sha256:{DIGEST_A}",
                }
            },
        ),
        ("experiments_docs_root", str(tmp_path / "ext-docs")),
    ):
        cfg_file.write_text(
            yaml.safe_dump(
                {
                    "project_name": "demo",
                    "research_policy": {
                        "enabled": True,
                        forbidden_key: forbidden_val,
                    },
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError, match=f"research_policy\\.{forbidden_key}"):
            load_config(repo)

    # Tracked config + local.yaml overlay merges cleanly; save_config strips local-only keys
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "project_name": "demo",
                "research_policy": {
                    "enabled": True,
                    "allowed_backends": ["sandbox-local"],
                    "max_budget": {"wall_seconds": 600},
                },
            }
        ),
        encoding="utf-8",
    )
    ext_docs = tmp_path / "external-docs"
    ext_docs.mkdir()
    local_overrides_path(repo).write_text(
        yaml.safe_dump(
            {
                "research_policy": {
                    "experiments_docs_root": str(ext_docs),
                    "backend_bindings": {
                        "sandbox-local": {
                            "isolation_mode": "isolated_container",
                            "image_digest": f"ghcr.io/org/r@sha256:{DIGEST_A}",
                            "fixed_argv": ["--strict"],
                        }
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    loaded = load_config(repo, env={})
    assert loaded.research_policy.enabled is True
    assert loaded.research_policy.experiments_docs_root == str(ext_docs)
    assert "sandbox-local" in loaded.research_policy.backend_bindings

    # Write-back strips local-only fields so tracked config stays clean
    save_config(repo, loaded)
    dumped_after_save = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert "backend_bindings" not in dumped_after_save.get("research_policy", {})
    assert "experiments_docs_root" not in dumped_after_save.get("research_policy", {})

    # Multi-project workspace defaults & project config reject local-only research_policy keys
    ws_root = tmp_path / "ws-research"
    ws_cfg = WorkspaceConfig(
        research_policy=ResearchPolicyConfig(enabled=True, allowed_backends=["sandbox-local"])
    )
    save_workspace_config(ws_root, ws_cfg)
    proj_dir = project_dir_path(ws_root, ws_cfg, "svc")
    save_project_config(
        proj_dir,
        ProjectConfig(
            project_name="svc",
            repo_path=str(temp_repo),
            research_policy=ResearchPolicyConfig(
                enabled=True,
                experiments_docs_root=str(ext_docs),
            ),
        ),
    )
    saved_proj = yaml.safe_load(project_config_path(proj_dir).read_text(encoding="utf-8"))
    assert "experiments_docs_root" not in saved_proj.get("research_policy", {})
    ws_ctx = load_workspace_project_context(ws_root, "svc", env={})
    assert ws_ctx.config.research_policy.enabled is True

    # 2. ControlPolicyConfig research_deciders & research_operators + bot rejection
    auth_cfg = ProjectConfig(
        approval_policy=ApprovalPolicyConfig(bot_accounts=["forgecruise-bot"]),
        control_policy=ControlPolicyConfig(
            research_deciders=["alice"],
            research_operators=["bob"],
            require_actor=True,
        ),
    )
    assert authorize_control_actor(auth_cfg, ControlIntentKind.RESEARCH_DECIDE, "Alice") == "Alice"
    assert authorize_control_actor(auth_cfg, ControlIntentKind.RESEARCH_CANCEL, "bob") == "bob"
    with pytest.raises(ValueError, match="not authorized"):
        authorize_control_actor(auth_cfg, ControlIntentKind.RESEARCH_DECIDE, "bob")
    with pytest.raises(ValueError, match="not authorized"):
        authorize_control_actor(auth_cfg, ControlIntentKind.RESEARCH_CANCEL, "alice")
    with pytest.raises(ValueError, match="bot_accounts"):
        authorize_control_actor(
            auth_cfg.model_copy(
                update={
                    "control_policy": ControlPolicyConfig(
                        research_deciders=["forgecruise-bot[bot]"],
                        require_actor=True,
                    )
                }
            ),
            ControlIntentKind.RESEARCH_DECIDE,
            "app/forgecruise-bot",
        )
    strict_empty = ProjectConfig(control_policy=ControlPolicyConfig(require_actor=True))
    with pytest.raises(ValueError, match="require_actor is true"):
        authorize_control_actor(strict_empty, ControlIntentKind.RESEARCH_DECIDE, "alice")

    # 3. resolve_research_docs_paths validation (control-plane default, tool repo block, symlinks)
    docs_paths = resolve_research_docs_paths(ws_ctx)
    assert docs_paths.experiments_dir == (ws_ctx.control_root / "docs" / "experiments").resolve()
    assert docs_paths.adr_dir == (ws_ctx.control_root / "docs" / "adr").resolve()

    # Single-repo pointing at ForgeCruise tool checkout is rejected without explicit external root
    fake_tool_repo = tmp_path / "forgecruise-tool"
    (fake_tool_repo / "forgecruise").mkdir(parents=True)
    (fake_tool_repo / "forgecruise" / "models.py").write_text("", encoding="utf-8")
    (fake_tool_repo / "pyproject.toml").write_text('name = "forgecruise"\n', encoding="utf-8")
    tool_ctx = WorkspaceContext(
        mode=WorkspaceMode.SINGLE_REPO,
        workspace_root=fake_tool_repo,
        control_root=fake_tool_repo,
        config=ProjectConfig(),
        specs_root=fake_tool_repo / "specs",
        lessons_dir=fake_tool_repo / "specs" / "lessons",
        state_dir=fake_tool_repo / ".forgecruise" / "state",
        runtime_db=fake_tool_repo / ".forgecruise" / "state" / "runtime.db",
        worktrees_dir=fake_tool_repo / ".forgecruise" / "state" / "worktrees",
        target_repo=fake_tool_repo,
    )
    with pytest.raises(ConfigError, match="ForgeCruise tool repository"):
        resolve_research_docs_paths(tool_ctx, tool_repo_root=fake_tool_repo)

    # Explicit external experiments_docs_root override allows it safely
    tool_cfg_ext = ProjectConfig(
        research_policy=ResearchPolicyConfig(experiments_docs_root=str(ext_docs))
    )
    ext_resolved = resolve_research_docs_paths(
        tool_ctx, tool_cfg_ext, tool_repo_root=fake_tool_repo
    )
    assert ext_resolved.root == ext_docs.resolve()
    assert ext_resolved.experiments_dir == (ext_docs / "docs" / "experiments").resolve()

    # Overlap with .forgecruise/state/ or worktrees rejected (both via subdir and local root)
    with pytest.raises(ValidationError, match="\\.forgecruise"):
        ResearchPolicyConfig(experiments_docs_subdir=".forgecruise/state/experiments")
    state_root_cfg = ProjectConfig(
        research_policy=ResearchPolicyConfig(
            experiments_docs_root=str(ws_ctx.state_dir / "experiments")
        )
    )
    with pytest.raises(ConfigError, match="state_dir"):
        resolve_research_docs_paths(ws_ctx, state_root_cfg)
    ext_wt = tmp_path / "external-worktree-root"
    ext_wt.mkdir()
    wt_root_cfg = ProjectConfig(
        worktree_root=str(ext_wt),
        research_policy=ResearchPolicyConfig(experiments_docs_root=str(ext_wt / "experiments")),
    )
    with pytest.raises(ConfigError, match="worktree_root"):
        resolve_research_docs_paths(ws_ctx, wt_root_cfg)

    # Symlink escape in subdir rejected
    outside = tmp_path / "outside-target"
    outside.mkdir()
    (ext_docs / "docs").mkdir(exist_ok=True)
    symlink_exp = ext_docs / "docs" / "experiments"
    symlink_exp.symlink_to(outside)
    with pytest.raises(ConfigError, match="symlink"):
        resolve_research_docs_paths(tool_ctx, tool_cfg_ext, tool_repo_root=fake_tool_repo)


# ---------------------------------------------------------------------------
# 7. Auto-Fix Regression Coverage (f1..f11)
# ---------------------------------------------------------------------------


def test_reconciler_skips_expired_researching_runs_and_delivery_controls_isolated(
    temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """f1 & f2: Reconciler skips RESEARCHING; delivery controls reject research/Gate #5 runs."""
    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    store = RuntimeStore(temp_repo / ".forgecruise" / "state" / "runtime.db")
    try:
        research_spec = SpecContract(
            id="SPIKE-081",
            slug="res-reconcile",
            title="Research reconcile test",
            kind=SpecKind.SPIKE,
            status=SpecStatus.READY,
            target_branch="main",
            spec_review=True,
            spec_approved=True,
            research=_sample_contract(),
            body_markdown="## Goal\nReconcile isolation.\n",
        )
        delivery_spec = SpecContract(
            id="FIX-082",
            slug="plain-delivery",
            title="Plain delivery",
            kind=SpecKind.FIX,
            status=SpecStatus.READY,
            target_branch="main",
            allowed_paths=["app/"],
            body_markdown="## Goal\nOrdinary fix.\n",
        )
        closed_res_spec = SpecContract(
            id="SPIKE-083",
            slug="closed-research",
            title="Closed research",
            kind=SpecKind.SPIKE,
            status=SpecStatus.READY,
            target_branch="main",
            body_markdown="## Goal\nClosed research run.\n",
        )
        gate5_spec = SpecContract(
            id="SPIKE-084",
            slug="gate5-research",
            title="Gate 5 research",
            kind=SpecKind.SPIKE,
            status=SpecStatus.NEEDS_HUMAN,
            target_branch="main",
            body_markdown="## Goal\nGate 5 pause.\n",
        )
        for sp in (research_spec, delivery_spec, closed_res_spec, gate5_spec):
            spec_store.save_spec(sp)

        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=GitWorktreeSandbox(
                temp_repo,
                worktrees_root=temp_repo / ".forgecruise" / "state" / "worktrees",
                protected_paths=cfg.protected_paths,
                boundary_policy=cfg.boundary_policy,
            ),
            runner=MockRunner(),
            host=LocalGitAdapter(temp_repo, temp_repo / ".forgecruise" / "state" / "local_host.db"),
        )

        # Claim expired-lease RESEARCHING run alongside an expired-lease CODING run
        claimed = store.claim_research_attempt(
            project_id="demo",
            spec_id="SPIKE-081",
            spec_sha=compute_spec_sha(research_spec),
            base_oid=OID_40,
            policy_sha=DIGEST_C,
            backend="sandbox-local",
            budget=_sample_budget(),
            branch_name="fc/SPIKE-081-res-reconcile",
            target_branch="main",
            lease_ttl_sec=-60,
        )
        assert claimed is not None
        res_run, _attempt = claimed

        assert RunReconciler(engine.runtime).reconcile_interrupted_runs() == []
        assert store.list_runs(phases=[RunPhase.RESEARCHING]) == [res_run]
        assert ConcurrentScheduler(engine)._count_live_slots_by_project()[1] == 0
        ready, _ = engine.select_dispatchable_specs(max_slots=1)
        assert [spec.id for spec in ready] == [delivery_spec.id]

        coding_run = store.create_run(
            RunRecord(
                id="run-050",
                spec_id="FIX-082",
                phase=RunPhase.CODING,
                branch_name="fc/FIX-082-plain-delivery",
                target_branch="main",
                lease_expires_at="2020-01-01T00:00:00Z",
            )
        )

        # Exercise scheduler accounting without DeliveryRuntime's phase filter.
        with monkeypatch.context() as patch:
            patch.setattr(type(engine.runtime), "list_active_runs", EngineRuntime.list_active_runs)
            assert engine.runtime.list_active_runs() == [coding_run, res_run]
            scheduler = ConcurrentScheduler(engine, global_max_concurrent_runs=1)
            assert scheduler._count_live_slots_by_project() == ({engine.project_id: 1}, 1)

        recovered = engine.reconcile_interrupted_runs()
        recovered_ids = [r.id for r in recovered]
        assert coding_run.id in recovered_ids
        assert res_run.id not in recovered_ids
        reloaded_res = store.get_run(res_run.id)
        assert reloaded_res is not None
        assert reloaded_res.phase == RunPhase.RESEARCHING
        assert reloaded_res.needs_human_gate is None

        # Create RESEARCH_CLOSED and Gate #5 runs
        store.create_run(
            RunRecord(
                id="run-051",
                spec_id="SPIKE-083",
                phase=RunPhase.RESEARCH_CLOSED,
                branch_name="fc/SPIKE-083-closed-research",
                target_branch="main",
            )
        )
        store.create_run(
            RunRecord(
                id="run-052",
                spec_id="SPIKE-084",
                phase=RunPhase.NEEDS_HUMAN,
                needs_human_gate=NeedsHumanGate.RESEARCH_DECISION_REQUIRED,
                branch_name="fc/SPIKE-084-gate5-research",
                target_branch="main",
            )
        )

        # Direct delivery controls reject RESEARCHING, RESEARCH_CLOSED, Gate #5, and spec.research
        for target_id in ("SPIKE-081", "SPIKE-083", "SPIKE-084"):
            with pytest.raises(ValueError):
                engine.abort_spec(target_id)
            with pytest.raises(ValueError):
                engine.retry_spec(target_id)
            with pytest.raises(ValueError):
                engine.hold_spec(target_id, reason="nope")
            with pytest.raises(ValueError):
                engine.unhold_spec(target_id)
            with pytest.raises(ValueError):
                engine.set_verify_profile(target_id, profile="strict")
            with pytest.raises(ValueError):
                engine.approve_pr(target_id)

        # Scheduler intent handlers also reject delivery controls on research/Gate #5 runs
        intents = [
            store.enqueue_intent(kind=ControlIntentKind.ABORT, spec_id="SPIKE-081"),
            store.enqueue_intent(kind=ControlIntentKind.RETRY, spec_id="SPIKE-084"),
            store.enqueue_intent(
                kind=ControlIntentKind.HOLD, spec_id="SPIKE-083", payload={"reason": "no"}
            ),
            store.enqueue_intent(kind=ControlIntentKind.UNHOLD, spec_id="SPIKE-083"),
            store.enqueue_intent(
                kind=ControlIntentKind.SET_VERIFY_PROFILE,
                spec_id="SPIKE-081",
                payload={"profile": "strict"},
            ),
            store.enqueue_intent(kind=ControlIntentKind.APPROVE_PR, spec_id="SPIKE-084"),
        ]
        sched = ConcurrentScheduler(engine, interval=0.05)
        summary = sched.run_forever(max_cycles=1)
        assert summary.intents_failed == len(intents)
        for item in intents:
            settled = store.get_intent(item.id)
            assert settled is not None and settled.status == ControlIntentStatus.FAILED
        # Original runs remain intact
        reloaded_res_after = store.get_run(res_run.id)
        assert reloaded_res_after is not None and reloaded_res_after.phase == RunPhase.RESEARCHING
        reloaded_gate5 = store.get_run("run-052")
        assert reloaded_gate5 is not None and reloaded_gate5.phase == RunPhase.NEEDS_HUMAN
    finally:
        store.close()


def test_direct_stages_cli_claim_and_promotion_auto_depends_on(temp_repo: Path) -> None:
    """f3 & f4: spec claim & direct stages fail closed; create_promotion_spec skips research."""
    from forgecruise.cli.main import app as cli_app
    from typer.testing import CliRunner

    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    store = RuntimeStore(temp_repo / ".forgecruise" / "state" / "runtime.db")
    try:
        research_spec = SpecContract(
            id="SPIKE-091",
            slug="direct-stage-res",
            title="Direct stage research",
            kind=SpecKind.SPIKE,
            status=SpecStatus.READY,
            target_branch="feat/integration",
            spec_review=True,
            spec_approved=True,
            research=_sample_contract(),
            body_markdown="## Goal\nResearch on integration branch.\n",
        )
        delivery_member = SpecContract(
            id="FEAT-092",
            slug="normal-member",
            title="Normal member",
            kind=SpecKind.FEAT,
            status=SpecStatus.READY,
            target_branch="feat/integration",
            spec_review=True,
            spec_approved=True,
            allowed_paths=["app/"],
            body_markdown="## Goal\nNormal member.\n",
        )
        seeded_spec = SpecContract(
            id="FIX-093",
            slug="direct-stage-seed",
            title="Direct stage seed",
            kind=SpecKind.FIX,
            status=SpecStatus.READY,
            target_branch="main",
            spec_review=True,
            spec_approved=True,
            provenance_from="SPIKE-091",
            allowed_paths=["app/"],
            seed_binding=_sample_seed_binding("SPIKE-091"),
            body_markdown="## Goal\nSeeded fix.\n",
        )
        for sp in (research_spec, delivery_member, seeded_spec):
            spec_store.save_spec(sp)

        # f4: create_promotion_spec excludes research SPIKE from auto-derived depends_on
        promo = spec_store.create_promotion_spec(
            promote_from="feat/integration",
            target_branch="main",
        )
        assert "FEAT-092" in promo.depends_on
        assert "SPIKE-091" not in promo.depends_on

        # f3: CLI `forgecruise spec claim` fails closed for research SPIKE & seeded Spec
        runner = CliRunner()
        res_claim = runner.invoke(
            cli_app, ["spec", "claim", "SPIKE-091", "--path", str(temp_repo), "--json"]
        )
        assert res_claim.exit_code == 1
        assert "research-enabled" in res_claim.output.lower()

        seed_claim = runner.invoke(
            cli_app, ["spec", "claim", "FIX-093", "--path", str(temp_repo), "--json"]
        )
        assert seed_claim.exit_code == 1
        assert "seed_binding" in seed_claim.output.lower()

        assert not promotion_members_ready(promo, [delivery_member, research_spec])
        merged = delivery_member.model_copy(update={"status": SpecStatus.MERGED})
        assert promotion_members_ready(promo, [merged, research_spec])
        spec_store.save_spec(merged)
        spec_store.save_spec(
            promo.model_copy(update={"status": SpecStatus.READY, "spec_approved": True})
        )
        promo_claim = runner.invoke(
            cli_app, ["spec", "claim", promo.id, "--path", str(temp_repo), "--json"]
        )
        assert promo_claim.exit_code == 0, promo_claim.output

        # f3: Direct WorkflowEngine.execute_spec / dispatch_spec / converge_spec / approve_pr
        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=GitWorktreeSandbox(
                temp_repo,
                worktrees_root=temp_repo / ".forgecruise" / "state" / "worktrees",
                protected_paths=cfg.protected_paths,
                boundary_policy=cfg.boundary_policy,
            ),
            runner=MockRunner(),
            host=LocalGitAdapter(temp_repo, temp_repo / ".forgecruise" / "state" / "local_host.db"),
        )
        for blocked_spec in (research_spec, seeded_spec):
            with pytest.raises(ValueError):
                engine.execute_spec(blocked_spec)
            with pytest.raises(ValueError):
                engine.dispatch_spec(blocked_spec)
            with pytest.raises(ValueError):
                engine.converge_spec(blocked_spec)
        with pytest.raises(ValidationError, match="promote_from"):
            SpecContract.model_validate(
                {**seeded_spec.model_dump(), "promote_from": "feat/integration"}
            )
        # model_copy skips validation. Guard the coordinator before it can create a run.
        for blocked in (seeded_spec, research_spec):
            invalid = blocked.model_copy(update={"promote_from": "feat/source"})
            for execute in (
                engine.execute_spec,
                engine.converge_spec,
                engine.execute_promotion,
                engine.promotion.execute_promotion,
            ):
                with pytest.raises(ValueError, match="not admissible"):
                    execute(invalid)
        with pytest.raises(ValueError, match="not admissible"):
            engine.approve_pr(seeded_spec.id)
        assert store.list_runs() == []
    finally:
        store.close()


def test_docs_root_ancestor_symlinks_secondary_checkout_and_wheel_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """f5: Ancestor symlinks & secondary tool subdirs rejected; .venv wheel installs succeed."""
    import forgecruise.config.loader as config_loader_mod

    user_repo = tmp_path / "user-app"
    user_repo.mkdir()
    ctx = WorkspaceContext(
        mode=WorkspaceMode.SINGLE_REPO,
        workspace_root=user_repo,
        control_root=user_repo,
        config=ProjectConfig(),
        specs_root=user_repo / "specs",
        lessons_dir=user_repo / "specs" / "lessons",
        state_dir=user_repo / ".forgecruise" / "state",
        runtime_db=user_repo / ".forgecruise" / "state" / "runtime.db",
        worktrees_dir=user_repo / ".forgecruise" / "state" / "worktrees",
        target_repo=user_repo,
    )

    # 1. Ancestor symlink escape in experiments_docs_root rejected
    outside = tmp_path / "outside"
    outside.mkdir()
    parent_dir = tmp_path / "parent"
    parent_dir.mkdir()
    link_dir = parent_dir / "link"
    link_dir.symlink_to(outside)
    nested_via_link = link_dir / "nested"
    cfg_link = ProjectConfig(
        research_policy=ResearchPolicyConfig(experiments_docs_root=str(nested_via_link))
    )
    with pytest.raises(ConfigError, match="symlink"):
        resolve_research_docs_paths(ctx, cfg_link)

    # 2. Subdirectory of a secondary ForgeCruise checkout rejected
    secondary_fc = tmp_path / "fc-secondary-worktree"
    (secondary_fc / "forgecruise").mkdir(parents=True)
    (secondary_fc / "forgecruise" / "models.py").write_text("", encoding="utf-8")
    (secondary_fc / "pyproject.toml").write_text('name = "forgecruise"\n', encoding="utf-8")
    nested_in_fc = secondary_fc / "sub" / "docs-root"
    nested_in_fc.mkdir(parents=True)
    cfg_sec = ProjectConfig(
        research_policy=ResearchPolicyConfig(experiments_docs_root=str(nested_in_fc))
    )
    with pytest.raises(ConfigError, match="ForgeCruise tool repository"):
        resolve_research_docs_paths(ctx, cfg_sec)

    # 3. Simulated non-editable wheel install inside <user_repo>/.venv/.../site-packages succeeds
    fake_site_pkg = (
        user_repo
        / ".venv"
        / "lib"
        / "python3.12"
        / "site-packages"
        / "forgecruise"
        / "config"
        / "loader.py"
    )
    fake_site_pkg.parent.mkdir(parents=True)
    fake_site_pkg.write_text("", encoding="utf-8")
    monkeypatch.setattr(config_loader_mod, "__file__", str(fake_site_pkg))
    resolved = resolve_research_docs_paths(ctx)
    assert resolved.root == user_repo.resolve()
    assert resolved.experiments_dir == (user_repo / "docs" / "experiments").resolve()

    # 4. Verify monkeypatched loader.__file__ inside a nested tool checkout fails closed
    nested_tool = user_repo / "embedded-fc"
    nested_loader = nested_tool / "forgecruise" / "config" / "loader.py"
    nested_loader.parent.mkdir(parents=True)
    (nested_tool / "forgecruise" / "models.py").write_text("", encoding="utf-8")
    (nested_tool / "pyproject.toml").write_text('name = "forgecruise"\n', encoding="utf-8")
    nested_loader.write_text("", encoding="utf-8")
    monkeypatch.setattr(config_loader_mod, "__file__", str(nested_loader))
    with pytest.raises(ConfigError, match="ForgeCruise tool repository"):
        resolve_research_docs_paths(ctx)


def test_backend_cannot_inherit_cleared_workspace_credential(
    tmp_path: Path, temp_repo: Path
) -> None:
    from forgecruise.config import HostAuthConfig

    ws = tmp_path / "ws"
    key = "CUSTOM_CORP_PAT"
    cfg = WorkspaceConfig(
        defaults=ProjectConfig(host_auth=HostAuthConfig(provider="github", token_env=key))
    )
    save_workspace_config(ws, cfg)
    project = project_dir_path(ws, cfg, "demo")
    project.mkdir(parents=True)
    project_config_path(project).write_text(
        yaml.safe_dump({"repo_path": str(temp_repo), "host_auth": None}), encoding="utf-8"
    )
    assert load_workspace_project_context(ws, "demo", env={}).config.host_auth is None
    binding = {"isolation_mode": "trusted_local", "executable": "/opt/sim", "env_allowlist": [key]}
    policy = {"backend_bindings": {"sim": binding}}
    local_overrides_path(ws).write_text(
        yaml.safe_dump({"projects": {"demo": {"research_policy": policy}}}), encoding="utf-8"
    )
    with pytest.raises(ConfigError, match=key):
        load_workspace_project_context(ws, "demo", env={})


def test_backend_binding_hardening_atomic_merge_and_policy_sha_strict_parity(
    tmp_path: Path,
    temp_repo: Path,
) -> None:
    """f6, f7, f8, f9: Binding validation, atomic local.yaml merge, strict policy_sha parity."""
    from forgecruise.config import HostAuthConfig

    # f6: bool and NaN/Inf rejected in resource_limits
    for bad_limits in (
        {"cpus": True},
        {"cpus": False},
        {"cpus": float("nan")},
        {"cpus": float("inf")},
        {"cpus": float("-inf")},
    ):
        with pytest.raises(ValidationError):
            ResearchBackendBinding(
                isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
                executable="/usr/local/bin/runner",
                resource_limits=bad_limits,
            )

    # f7: read_only_mounts rejects :rw, docker.sock, system roots, relative paths
    for bad_mount in (
        "/:/host:rw",
        "/var/run/docker.sock:/var/run/docker.sock:ro",
        "/var/run/docker.sock:/mnt/sock",
        "/data/a:/mnt/a:rw",
        "/etc/passwd:/mnt/p:ro",
        "rel/path:/mnt/rel",
    ):
        with pytest.raises(ValidationError):
            ResearchBackendBinding(
                isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
                executable="/usr/local/bin/runner",
                read_only_mounts=[bad_mount],
            )
    valid_mount_binding = ResearchBackendBinding(
        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
        executable="/usr/local/bin/runner",
        read_only_mounts=["/data/datasets:/mnt/datasets:ro"],
        env_allowlist=["CUDA_VISIBLE_DEVICES"],
    )
    assert valid_mount_binding.read_only_mounts == ["/data/datasets:/mnt/datasets:ro"]

    # f7: env_allowlist rejects LD_PRELOAD, FOO=BAR, GEMINI_API_KEY, BITBUCKET_TOKEN, host creds
    for bad_env in ("LD_PRELOAD", "FOO=BAR", "GEMINI_API_KEY", "BITBUCKET_TOKEN"):
        with pytest.raises(ValidationError):
            ResearchBackendBinding(
                isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
                executable="/usr/local/bin/runner",
                env_allowlist=[bad_env],
            )
    with pytest.raises(ConfigError, match="MY_CUSTOM_HOST_CRED"):
        ProjectConfig(
            host_auth=HostAuthConfig(
                provider="github",
                token_env="MY_CUSTOM_HOST_CRED",
            ),
            research_policy=ResearchPolicyConfig(
                backend_bindings={
                    "b1": ResearchBackendBinding(
                        isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
                        executable="/usr/local/bin/runner",
                        env_allowlist=["MY_CUSTOM_HOST_CRED"],
                    )
                }
            ),
        )

    # f8: atomic per-backend replacement, {} clearing, and {b1: null} clearing in local.yaml
    ws_root = tmp_path / "ws-merge-bindings"
    ws_cfg = WorkspaceConfig(research_policy=ResearchPolicyConfig(enabled=True))
    save_workspace_config(ws_root, ws_cfg)
    for pid in ("p-override", "p-clear-all", "p-clear-one"):
        pdir = project_dir_path(ws_root, ws_cfg, pid)
        save_project_config(pdir, ProjectConfig(project_name=pid, repo_path=str(temp_repo)))

    local_overrides_path(ws_root).write_text(
        yaml.safe_dump(
            {
                "research_policy": {
                    "backend_bindings": {
                        "b1": {
                            "isolation_mode": "isolated_container",
                            "image_digest": f"ghcr.io/org/img@sha256:{DIGEST_A}",
                            "fixed_argv": ["--container-flag"],
                            "read_only_mounts": ["/data/ref:/mnt/ref:ro"],
                        },
                        "b2": {
                            "isolation_mode": "trusted_local",
                            "executable": "/usr/local/bin/b2",
                        },
                    }
                },
                "projects": {
                    "p-override": {
                        "research_policy": {
                            "backend_bindings": {
                                "b1": {
                                    "isolation_mode": "trusted_local",
                                    "executable": "/usr/local/bin/local-b1",
                                }
                            }
                        }
                    },
                    "p-clear-all": {
                        "research_policy": {
                            "backend_bindings": {},
                        }
                    },
                    "p-clear-one": {
                        "research_policy": {
                            "backend_bindings": {
                                "b1": None,
                            }
                        }
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    ctx_over = load_workspace_project_context(ws_root, "p-override", env={})
    b1_over = ctx_over.config.research_policy.backend_bindings["b1"]
    assert b1_over.isolation_mode == ResearchIsolationMode.TRUSTED_LOCAL
    assert b1_over.executable == "/usr/local/bin/local-b1"
    assert b1_over.image_digest is None
    assert b1_over.fixed_argv == []
    assert b1_over.read_only_mounts == []
    assert "b2" in ctx_over.config.research_policy.backend_bindings

    ctx_clear_all = load_workspace_project_context(ws_root, "p-clear-all", env={})
    assert ctx_clear_all.config.research_policy.backend_bindings == {}

    ctx_clear_one = load_workspace_project_context(ws_root, "p-clear-one", env={})
    assert "b1" not in ctx_clear_one.config.research_policy.backend_bindings
    assert "b2" in ctx_clear_one.config.research_policy.backend_bindings

    # f9: Mapping vs ResearchPolicyConfig parity & malformed type rejection in policy_sha
    raw_policy: dict[str, Any] = {
        "enabled": True,
        "allowed_backends": [" b1 ", "b1", "b2"],
        "require_isolated_for_untrusted": None,
        "experiments_docs_subdir": "./docs/experiments/",
        "adr_docs_subdir": "docs/adr/",
        "backend_bindings": {
            " b1 ": {
                "isolation_mode": "trusted_local",
                "executable": "/usr/local/bin/b1",
                "image_digest": "   ",
                "env_allowlist": ["CUDA_VISIBLE_DEVICES", "CUDA_VISIBLE_DEVICES"],
                "read_only_mounts": ["/data/ref:/mnt/ref:ro", "/data/ref:/mnt/ref:ro"],
                "resource_limits": {" cpus ": 4},
            }
        },
    }
    validated_policy = ResearchPolicyConfig.model_validate(raw_policy)
    assert compute_research_policy_sha(
        backend="b1", policy=raw_policy
    ) == compute_research_policy_sha(backend="b1", policy=validated_policy)

    for bad_policy in (
        123,
        {"enabled": "false"},
        {"allowed_backends": "abc"},
        {"require_isolated_for_untrusted": "yes"},
    ):
        with pytest.raises((TypeError, ValueError)):
            compute_research_policy_sha(backend="b1", policy=bad_policy)


def test_wire_model_frozen_request_maps_and_sqlite_int_bounds(tmp_path: Path) -> None:
    """f10 & f11: ResearchRequest maps immutable/hashable/bounded; seed & exit_code bounded."""
    req = ResearchRequest(
        project_id="demo",
        spec_id="SPIKE-001",
        run_id="run-001",
        attempt_id="att-run-001-e1",
        epoch=1,
        spec_sha=DIGEST_A,
        base_oid=OID_40,
        input_manifest_sha=DIGEST_B,
        effective_budget=_sample_budget(),
        contract=_sample_contract(),
        backend_identity={"name": "sandbox-local"},
        plan_commitments={"evaluation_plan_sha": DIGEST_A},
    )
    assert isinstance(hash(req), int)
    with pytest.raises(TypeError):
        req.backend_identity["tamper"] = "x"  # type: ignore[index]
    with pytest.raises(TypeError):
        req.plan_commitments["tamper"] = DIGEST_B  # type: ignore[index]

    # JSON schema emits maxProperties
    req_schema = ResearchRequest.model_json_schema()
    assert req_schema["properties"]["backend_identity"]["maxProperties"] == 64
    assert req_schema["properties"]["plan_commitments"]["maxProperties"] == 64

    # Pre-allocation oversized mapping rejected cleanly
    with pytest.raises(ValidationError):
        ResearchRequest(
            project_id="demo",
            spec_id="SPIKE-001",
            run_id="run-001",
            attempt_id="att-run-001-e1",
            epoch=1,
            spec_sha=DIGEST_A,
            base_oid=OID_40,
            input_manifest_sha=DIGEST_B,
            effective_budget=_sample_budget(),
            contract=_sample_contract(),
            backend_identity={f"k{i}": "v" for i in range(65)},
        )

    # f11: SQLite INT64 bounds on ExperimentTrial.seed and INT32 bounds on ResearchJob.exit_code
    for bad_seed in (2**63, -(2**63) - 1):
        with pytest.raises(ValidationError):
            ExperimentTrial(trial_id="t-bad", seq=1, state="completed", seed=bad_seed)
    ok_trial = ExperimentTrial(trial_id="t-max", seq=1, state="completed", seed=(2**63) - 1)
    assert ok_trial.seed == (2**63) - 1

    # Confirm max int64 seed persists cleanly in SQLite research_trials without OverflowError
    with RuntimeStore(tmp_path / "seed_bounds.db") as store:
        claimed = store.claim_research_attempt(
            project_id="demo",
            spec_id="SPIKE-001",
            spec_sha=DIGEST_A,
            base_oid=OID_40,
            policy_sha=DIGEST_C,
            backend="sandbox-local",
            budget=_sample_budget(),
            branch_name="fc/SPIKE-001-test",
            target_branch="main",
        )
        assert claimed is not None
        _, att = claimed
        with store._write_tx():  # noqa: SLF001
            store._conn.execute(  # noqa: SLF001
                """
                INSERT INTO research_trials (
                    attempt_id, trial_id, seq, seq_hash, seed, state, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, '2026-12-30T12:00:00Z')
                """,
                (
                    att.attempt_id,
                    ok_trial.trial_id,
                    ok_trial.seq,
                    DIGEST_D,
                    ok_trial.seed,
                    "completed",
                ),
            )

    for bad_rc in (2**31, -(2**31) - 1):
        with pytest.raises(ValidationError):
            ResearchJob(
                attempt_id="att-1",
                backend="b1",
                job_handle="h-1",
                request_sha=DIGEST_A,
                state="failed",
                exit_code=bad_rc,
            )
