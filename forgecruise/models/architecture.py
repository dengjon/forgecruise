"""Pydantic contracts for AST architecture snapshots, structural diffs, and blast radius."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ArchitectureModuleNode(BaseModel):
    """Single analyzed source module in an `ArchitectureSnapshot`."""

    model_config = ConfigDict(extra="forbid")

    module_id: str = Field(min_length=1)
    file_path: str = Field(min_length=1)
    layer: str = Field(min_length=1)
    loc: int = Field(default=0, ge=0)
    class_count: int = Field(default=0, ge=0)
    function_count: int = Field(default=0, ge=0)
    symbols: list[str] = Field(default_factory=list)
    imports: list[str] = Field(default_factory=list)
    imported_by: list[str] = Field(default_factory=list)
    health: Literal["healthy", "watch", "hotspot"] = "healthy"
    summary: str = ""


class ArchitectureEdge(BaseModel):
    """Directed internal dependency edge between two modules."""

    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1)
    target: str = Field(min_length=1)
    is_violation: bool = False
    violation_reason: str = ""


class ArchitectureLayerSummary(BaseModel):
    """Aggregated size and hotspot counts for one architectural layer."""

    model_config = ConfigDict(extra="forbid")

    layer: str = Field(min_length=1)
    label: str = Field(min_length=1)
    module_count: int = Field(default=0, ge=0)
    total_loc: int = Field(default=0, ge=0)
    hotspot_count: int = Field(default=0, ge=0)


class ArchitectureSnapshot(BaseModel):
    """Read-only live architecture map derived deterministically from source ASTs."""

    model_config = ConfigDict(extra="forbid")

    generated_at: str
    head_sha: str | None = None
    project_id: str | None = None
    total_modules: int = Field(default=0, ge=0)
    total_loc: int = Field(default=0, ge=0)
    violation_count: int = Field(default=0, ge=0)
    layers: list[ArchitectureLayerSummary] = Field(default_factory=list)
    modules: list[ArchitectureModuleNode] = Field(default_factory=list)
    edges: list[ArchitectureEdge] = Field(default_factory=list)


class SymbolChange(BaseModel):
    """Single class/function/method/export symbol diff detected between base and head."""

    model_config = ConfigDict(extra="forbid")

    file_path: str = Field(min_length=1)
    symbol_name: str = Field(min_length=1)
    symbol_kind: Literal["class", "function", "method", "export"]
    change_type: Literal["added", "removed", "modified"]
    signature_changed: bool = False


class DependencyEdgeChange(BaseModel):
    """Added or removed internal module dependency edge between base and head."""

    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1)
    target: str = Field(min_length=1)
    change_type: Literal["added", "removed"]
    is_architecture_drift: bool = False


class BlastRadiusSummary(BaseModel):
    """2-hop upstream blast-radius and interface-risk summary for a Run diff."""

    model_config = ConfigDict(extra="forbid")

    risk_level: Literal["low", "medium", "high"] = "low"
    direct_modules: list[str] = Field(default_factory=list)
    impacted_upstream_modules: list[str] = Field(default_factory=list)
    impacted_depth_1: list[str] = Field(default_factory=list)
    impacted_depth_2: list[str] = Field(default_factory=list)
    public_signature_changes: int = Field(default=0, ge=0)
    new_dependency_edges: int = Field(default=0, ge=0)
    architecture_drift_edges: int = Field(default=0, ge=0)


class StructuralDiff(BaseModel):
    """Deterministic symbol, dependency, and 2-hop blast-radius diff attached to a Run."""

    model_config = ConfigDict(extra="forbid")

    base_sha: str | None = None
    head_sha: str | None = None
    symbol_changes: list[SymbolChange] = Field(default_factory=list)
    dependency_changes: list[DependencyEdgeChange] = Field(default_factory=list)
    blast_radius: BlastRadiusSummary = Field(default_factory=BlastRadiusSummary)
