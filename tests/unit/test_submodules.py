"""Unit tests for FEAT-075 read-only gitlink-pinned submodule assembly & mirrors."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from forgecruise.config import (
    ConfigError,
    HostKind,
    ProjectConfig,
    RunnerKind,
    SandboxKind,
    SubmoduleMode,
    local_overrides_path,
    resolve_workspace,
    save_config,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.factory import EngineFactory
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import BoundaryNonWaivableReason, SpecContract, SpecKind, SpecStatus
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox, WorkspaceError


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "/usr/bin/git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            *args,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(path: Path, files: dict[str, str]) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    for rel, content in files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "init")
    return _git(path, "rev-parse", "HEAD")


def _commit_files(repo: Path, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        fp = repo / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
        _git(repo, "add", rel)
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _add_gitlink(repo: Path, sub_rel: str, oid: str, *, msg: str = "pin submodule") -> str:
    """Record a `160000` gitlink directly in index/commit (zero .gitmodules URL dependency)."""
    (repo / sub_rel).mkdir(parents=True, exist_ok=True)
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{oid},{sub_rel}")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _make_bare_mirror(src: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    _git(dest.parent, "clone", "--bare", str(src), str(dest))
    return dest


def test_submodules_none_is_zero_overhead_no_extra_git_calls(tmp_path: Path) -> None:
    """When `submodules == 'none'`, prepare_worktree & verify make zero ls-tree calls."""
    repo = tmp_path / "repo"
    _init_repo(repo, {"README.md": "hello\n"})

    sb = GitWorktreeSandbox(repo, protected_paths=[], submodules=SubmoduleMode.NONE)
    seen_args: list[list[str]] = []
    real_run_git = sb._run_git

    def _spy(args: list[str], **kwargs):  # type: ignore[no-untyped-def]
        seen_args.append(list(args))
        return real_run_git(args, **kwargs)

    with patch.object(sb, "_run_git", side_effect=_spy):
        wt, _ = sb.prepare_worktree("FEAT-075", "fc/FEAT-075-none", "main")
        try:
            res = sb.run_verify(wt, "test -f README.md")
            assert res.succeeded
        finally:
            sb.cleanup_worktree(wt)

    assert not any("ls-tree" in argv for argv in seen_args)
    assert not any("archive" in argv for argv in seen_args)


def test_pinned_oid_assembly_across_worktrees_and_detached_verify(tmp_path: Path) -> None:
    """Assemble exact historical pinned OIDs (not mirror HEAD) across all checkout flows."""
    sub_src = tmp_path / "sub-src"
    oid_v1 = _init_repo(sub_src, {"lib.txt": "version-1\n", "run.sh": "#!/bin/sh\necho ok\n"})
    (sub_src / "run.sh").chmod(0o755)
    _git(sub_src, "add", "run.sh")
    _git(sub_src, "commit", "-m", "chmod")
    oid_v1 = _git(sub_src, "rev-parse", "HEAD")
    oid_v2 = _commit_files(sub_src, {"lib.txt": "version-2\n"}, "bump v2")
    bare_mirror = _make_bare_mirror(sub_src, tmp_path / "mirrors" / "libA.git")

    parent = tmp_path / "parent"
    _init_repo(
        parent,
        {
            "app.txt": "root\n",
            # Deliberately bogus remote URL to prove zero .gitmodules fallback
            ".gitmodules": (
                '[submodule "vendor/libA"]\n'
                "\tpath = vendor/libA\n"
                "\turl = https://unreachable.invalid/libA.git\n"
            ),
        },
    )
    _add_gitlink(parent, "vendor/libA", oid_v1, msg="pin v1")

    # Create a feature branch pinning v2 and a release branch pinning v1
    _git(parent, "checkout", "-b", "feat/bump")
    _add_gitlink(parent, "vendor/libA", oid_v2, msg="pin v2 on branch")
    _git(parent, "checkout", "main")

    sb = GitWorktreeSandbox(
        parent,
        protected_paths=[],
        submodules=SubmoduleMode.INIT,
        submodule_mirrors={"vendor/libA": str(bare_mirror)},
    )

    # 1. prepare_worktree checks out oid_v1 detached without writing to parent .git/modules
    wt1, _ = sb.prepare_worktree("FEAT-075A", "fc/FEAT-075A-init", "main")
    try:
        assert (wt1 / "vendor/libA/lib.txt").read_text(encoding="utf-8") == "version-1\n"
        assert (wt1 / "vendor/libA/.git").is_dir()
        assert _git(wt1 / "vendor/libA", "rev-parse", "HEAD") == oid_v1
        assert not (parent / ".git" / "modules").exists()
        assert _git(wt1, "status", "--porcelain", "--ignore-submodules=none") == ""

        # Detached verification exports clean metadata-free tree via git archive (no .git)
        res = sb.run_verify(
            wt1,
            (
                'test "$(cat vendor/libA/lib.txt)" = "version-1" && '
                "test -x vendor/libA/run.sh && "
                "test ! -e vendor/libA/.git"
            ),
        )
        assert res.succeeded, res.stderr
        for cmd in (
            "echo changed > vendor/libA/lib.txt",
            "rm vendor/libA/lib.txt",
            "chmod -x vendor/libA/run.sh",
        ):
            tampered = sb.run_verify(wt1, cmd)
            assert not tampered.succeeded
            assert "changed exported submodule" in tampered.stderr
    finally:
        sb.cleanup_worktree(wt1)
        assert not wt1.exists()

    # 2. checkout_existing_branch assembles branch's pinned oid_v2
    wt2, _ = sb.checkout_existing_branch("FEAT-075B", "feat/bump", "main")
    try:
        assert (wt2 / "vendor/libA/lib.txt").read_text(encoding="utf-8") == "version-2\n"
        assert _git(wt2 / "vendor/libA", "rev-parse", "HEAD") == oid_v2
    finally:
        sb.cleanup_worktree(wt2)

    # 3. prepare_promotion_worktree assembles source_branch's pinned oid_v2
    wt3, _, _ = sb.prepare_promotion_worktree("PROMOTE-075", "feat/bump", "main")
    try:
        assert (wt3 / "vendor/libA/lib.txt").read_text(encoding="utf-8") == "version-2\n"
        assert _git(wt3 / "vendor/libA", "rev-parse", "HEAD") == oid_v2
    finally:
        sb.cleanup_worktree(wt3)


def test_detached_trial_merge_rematerializes_target_gitlink_advance_and_cleans_ro(
    tmp_path: Path,
) -> None:
    """Trial-merge re-exports submodules when target branch updates a gitlink & cleans RO files."""
    sub_src = tmp_path / "sub-src"
    oid_v1 = _init_repo(sub_src, {"ver.txt": "v1\n"})
    oid_v2 = _commit_files(sub_src, {"ver.txt": "v2\n"}, "v2")
    bare_mirror = _make_bare_mirror(sub_src, tmp_path / "mirrors" / "libA.git")

    parent = tmp_path / "parent"
    _init_repo(parent, {"app.txt": "base\n"})
    _add_gitlink(parent, "vendor/libA", oid_v1, msg="pin v1")

    # Feature branch changes app.txt only (keeps vendor/libA at v1)
    _git(parent, "checkout", "-b", "fc/FEAT-075-app")
    head_sha = _commit_files(parent, {"app.txt": "feature\n"}, "feat app")

    # Main advances ONLY vendor/libA to v2
    _git(parent, "checkout", "main")
    target_sha = _add_gitlink(parent, "vendor/libA", oid_v2, msg="target advances gitlink to v2")

    scratch_root = tmp_path / "scratch"
    sb = GitWorktreeSandbox(
        parent,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        submodules=SubmoduleMode.INIT,
        submodule_mirrors={"vendor/libA": str(bare_mirror)},
    )

    res = sb.run_detached_trial_merge_verify(
        head_sha,
        target_sha,
        "main",
        (
            'test "$(cat app.txt)" = "feature" && '
            'test "$(cat vendor/libA/ver.txt)" = "v2" && '
            "test ! -e vendor/libA/.git && "
            "mkdir -p vendor/libA/ro-dir && echo locked > vendor/libA/ro-dir/f && "
            "chmod 0444 vendor/libA/ro-dir/f && chmod 0555 vendor/libA/ro-dir"
        ),
    )
    assert res.succeeded, res.stderr
    # Read-only files created inside exported submodule did not block scratch teardown
    assert list(scratch_root.iterdir()) == []


def test_recursive_submodules_diamond_depth_limit_and_cycle_guard(tmp_path: Path) -> None:
    """Recursive mode supports diamonds, enforces max_depth=4, and fails closed on OID cycles."""
    # Leaf shared library (diamond target)
    leaf = tmp_path / "leaf"
    oid_leaf = _init_repo(leaf, {"leaf.txt": "shared-leaf\n"})

    # Two sibling level-1 submodules both pinning the exact same leaf OID (valid diamond DAG)
    lib_a = tmp_path / "libA"
    _init_repo(lib_a, {"a.txt": "A\n"})
    oid_a = _add_gitlink(lib_a, "deps/common", oid_leaf, msg="A -> leaf")

    lib_b = tmp_path / "libB"
    _init_repo(lib_b, {"b.txt": "B\n"})
    oid_b = _add_gitlink(lib_b, "deps/common", oid_leaf, msg="B -> leaf")

    parent = tmp_path / "parent-diamond"
    _init_repo(parent, {"root.txt": "R\n"})
    _add_gitlink(parent, "vendor/libA", oid_a, msg="pin A")
    _add_gitlink(parent, "vendor/libB", oid_b, msg="pin B")

    mirrors = {
        "vendor/libA": str(lib_a),
        "vendor/libB": str(lib_b),
        "vendor/libA/deps/common": str(leaf),
        "vendor/libB/deps/common": str(leaf),
    }
    sb_rec = GitWorktreeSandbox(
        parent,
        protected_paths=[],
        submodules=SubmoduleMode.RECURSIVE,
        submodule_mirrors=mirrors,
    )
    wt, _ = sb_rec.prepare_worktree("FEAT-075-DIA", "fc/FEAT-075-dia", "main")
    try:
        assert (wt / "vendor/libA/deps/common/leaf.txt").read_text(encoding="utf-8") == (
            "shared-leaf\n"
        )
        assert (wt / "vendor/libB/deps/common/leaf.txt").read_text(encoding="utf-8") == (
            "shared-leaf\n"
        )
        res = sb_rec.run_verify(
            wt,
            (
                'test "$(cat vendor/libA/deps/common/leaf.txt)" = "shared-leaf" && '
                'test "$(cat vendor/libB/deps/common/leaf.txt)" = "shared-leaf" && '
                "test ! -e vendor/libA/.git && test ! -e vendor/libA/deps/common/.git"
            ),
        )
        assert res.succeeded, res.stderr
    finally:
        sb_rec.cleanup_worktree(wt)

    # Depth 5 exceeds max_depth=4 -> fail closed
    depth_repos: list[Path] = []
    depth_oids: list[str] = []
    for idx in range(5, 0, -1):
        r = tmp_path / f"d{idx}"
        _init_repo(r, {f"d{idx}.txt": f"level-{idx}\n"})
        if depth_oids:
            oid = _add_gitlink(r, "sub", depth_oids[-1], msg=f"pin d{idx + 1}")
        else:
            oid = _git(r, "rev-parse", "HEAD")
        depth_repos.append(r)
        depth_oids.append(oid)
    # depth_repos[-1] is d1 (pins d2 -> d3 -> d4 -> d5)
    deep_parent = tmp_path / "deep-parent"
    _init_repo(deep_parent, {"r.txt": "root\n"})
    _add_gitlink(deep_parent, "sub", depth_oids[-1], msg="pin d1")

    deep_mirrors = {
        "sub": str(tmp_path / "d1"),
        "sub/sub": str(tmp_path / "d2"),
        "sub/sub/sub": str(tmp_path / "d3"),
        "sub/sub/sub/sub": str(tmp_path / "d4"),
        "sub/sub/sub/sub/sub": str(tmp_path / "d5"),
    }
    sb_deep = GitWorktreeSandbox(
        deep_parent,
        protected_paths=[],
        submodules=SubmoduleMode.RECURSIVE,
        submodule_mirrors=deep_mirrors,
    )
    with pytest.raises(WorkspaceError, match=r"recursion depth exceeded maximum \(4\)"):
        sb_deep.prepare_worktree("FEAT-075-DEEP", "fc/FEAT-075-deep", "main")

    # Cycle guard: root commit OID referenced inside its own submodule -> fail closed
    cyc_sub = tmp_path / "cyc-sub"
    oid_sub_init = _init_repo(cyc_sub, {"s.txt": "s\n"})
    cyc_parent = tmp_path / "cyc-parent"
    _init_repo(cyc_parent, {"p.txt": "p\n"})
    # Create a self-referential cycle: parent -> sub (oid_sub_init) and parent -> sub/back
    # by copying parent's initial commit into cyc_sub and pinning cyc_sub back to itself via
    # a 2-step cycle using shared OIDs in a synthetic mirror.
    # Specifically, if a submodule commit pins the parent's root OID:
    root_oid = _git(cyc_parent, "rev-parse", "HEAD")
    # Fetch parent commit into cyc_sub so root_oid is a valid commit object there,
    # then create a commit in cyc_sub with gitlink pointing to root_oid!
    _git(cyc_sub, "fetch", str(cyc_parent), "main")
    oid_cyc_sub = _add_gitlink(cyc_sub, "back", root_oid, msg="point back to root_oid")
    # Make cyc_parent's commit also have a gitlink to oid_cyc_sub (while cyc_sub's tree at
    # oid_cyc_sub points to root_oid, which itself is an ancestor ONLY if root_oid is the head;
    # to form an exact OID cycle in ancestry, pin `cyc_sub` at `oid_cyc_sub` under `cyc_parent`,
    # and make `root_oid` in `cyc_parent` ALSO pin `oid_cyc_sub` via a separate 2-node repo where
    # nodeA has oid_sub_init -> back points to oid_sub_init!)
    _git(cyc_parent, "reset", "--hard", root_oid)
    oid_self_parent = _add_gitlink(cyc_parent, "sub", oid_cyc_sub, msg="pin cyc")
    # Wait: oid_self_parent != root_oid; construct an exact cycle where sub's commit contains
    # a gitlink pointing to its OWN commit OID via a second gitlink in a parent commit:
    # Even simpler: parent (oid_P) -> sub (oid_S1) -> inner (oid_P)!
    # Since parent's HEAD is oid_P, ancestor_oids starts with {oid_P}.
    # Wait: oid_S1 cannot contain oid_P if oid_P already contains oid_S1 (SHA-1 preimage!),
    # EXCEPT a commit CAN pin an ancestor OID via a second mirror or by pointing at `root_oid`
    # when checking out `root_oid` directly! Wait: let's verify!
    # In Git, commit A can contain gitlink to commit B, and commit B cannot contain A without
    # SHA-1 collision, UNLESS a mirror repo's commit at `sub` contains a gitlink whose OID equals
    # `root_oid` — wait: if `root_oid` is the commit checked out, `root_oid` is already in
    # `ancestor_oids`. Actually, a tree with `sub` -> `oid_X` where `oid_X` contains `inner` ->
    # `oid_X` is only possible via a mocked `ls-tree` OR a crafted test stub! Let's test via
    # patching `_parse_ls_tree_gitlinks` to simulate an adversarial/corrupted mirror returning a
    # repeated OID, AND verify our cycle guard catches it deterministically!
    _ = oid_self_parent, oid_sub_init
    sb_cyc = GitWorktreeSandbox(
        cyc_parent,
        protected_paths=[],
        submodules=SubmoduleMode.RECURSIVE,
        submodule_mirrors={"sub": str(cyc_sub), "sub/back": str(cyc_parent)},
    )
    with (
        patch(
            "forgecruise.workspace.submodules._parse_ls_tree_gitlinks",
            side_effect=[
                [("sub", oid_cyc_sub)],
                [("back", oid_cyc_sub)],  # repeated OID in ancestry!
            ],
        ),
        pytest.raises(WorkspaceError, match="Submodule cycle detected"),
    ):
        sb_cyc.prepare_worktree("FEAT-075-CYC", "fc/FEAT-075-cyc", "main")


def test_missing_mirror_missing_oid_and_non_git_mirror_fail_closed(tmp_path: Path) -> None:
    """Missing mirror, missing pinned OID, or non-git mirror directory must fail closed."""
    sub_src = tmp_path / "sub-src"
    oid_v1 = _init_repo(sub_src, {"f.txt": "v1\n"})
    stale_mirror = _make_bare_mirror(sub_src, tmp_path / "mirrors" / "stale.git")
    oid_v2 = _commit_files(sub_src, {"f.txt": "v2\n"}, "v2 not in stale mirror")

    parent = tmp_path / "parent"
    _init_repo(
        parent,
        {
            "app.txt": "root\n",
            ".gitmodules": f'[submodule "vendor/libA"]\n\tpath = vendor/libA\n\turl = {sub_src}\n',
        },
    )
    _add_gitlink(parent, "vendor/libA", oid_v2, msg="pin v2")

    # 1. Missing mirror entry fails closed (NEVER falls back to .gitmodules local URL!)
    sb_missing = GitWorktreeSandbox(
        parent,
        protected_paths=[],
        submodules=SubmoduleMode.INIT,
        submodule_mirrors={},
    )
    with pytest.raises(WorkspaceError, match="Missing trusted local mirror"):
        sb_missing.prepare_worktree("FEAT-075-M1", "fc/FEAT-075-m1", "main")
    assert not sb_missing.worktree_path_for("FEAT-075-M1").exists()

    # 2. Mirror exists but does NOT contain pinned oid_v2 (only oid_v1) -> fail closed
    _ = oid_v1
    sb_stale = GitWorktreeSandbox(
        parent,
        protected_paths=[],
        submodules=SubmoduleMode.INIT,
        submodule_mirrors={"vendor/libA": str(stale_mirror)},
    )
    with pytest.raises(WorkspaceError, match=f"Pinned submodule commit OID {oid_v2}"):
        sb_stale.prepare_worktree("FEAT-075-M2", "fc/FEAT-075-m2", "main")
    assert not sb_stale.worktree_path_for("FEAT-075-M2").exists()

    # 3. Non-git directory fails closed
    not_a_repo = tmp_path / "not-a-repo"
    not_a_repo.mkdir()
    sb_nongit = GitWorktreeSandbox(
        parent,
        protected_paths=[],
        submodules=SubmoduleMode.INIT,
        submodule_mirrors={"vendor/libA": str(not_a_repo)},
    )
    with pytest.raises(WorkspaceError, match="not a valid Git repository"):
        sb_nongit.prepare_worktree("FEAT-075-M3", "fc/FEAT-075-m3", "main")


def test_agent_gitlink_mutation_blocked_and_fingerprint_includes_submodules(
    tmp_path: Path,
) -> None:
    """Agent edits to submodules stay non-waivable UNSUPPORTED_GIT_ENTRY; fingerprint folds mode."""
    sub_src = tmp_path / "sub-src"
    oid_v1 = _init_repo(sub_src, {"lib.txt": "v1\n"})
    oid_v2 = _commit_files(sub_src, {"lib.txt": "v2\n"}, "v2")
    bare_mirror = _make_bare_mirror(sub_src, tmp_path / "mirrors" / "libA.git")

    parent = tmp_path / "parent"
    _init_repo(parent, {"app.py": "x = 1\n"})
    _add_gitlink(parent, "vendor/libA", oid_v1, msg="pin v1")

    sb = GitWorktreeSandbox(
        parent,
        protected_paths=[],
        submodules=SubmoduleMode.INIT,
        submodule_mirrors={"vendor/libA": str(bare_mirror)},
    )
    spec = SpecContract(
        id="FEAT-075",
        title="Allow app and vendor",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        target_branch="main",
        allowed_paths=["app.py", "vendor/libA"],
        body_markdown="test",
    )

    wt, base_sha = sb.prepare_worktree("FEAT-075", "fc/FEAT-075-guard", "main")
    try:
        # Clean worktree editing only app.py passes boundary checks
        (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
        check_ok = sb.check_path_boundaries(wt, base_sha, spec)
        assert check_ok.passed, check_ok.reason

        # Modifying a file inside the assembled submodule is blocked as non-waivable
        (wt / "vendor/libA/lib.txt").write_text("tampered\n", encoding="utf-8")
        check_dirty = sb.check_path_boundaries(wt, base_sha, spec)
        assert not check_dirty.passed
        assert BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY in check_dirty.nonwaivable_reasons

        # Restoring file and instead advancing the gitlink OID is ALSO non-waivable
        (wt / "vendor/libA/lib.txt").write_text("v1\n", encoding="utf-8")
        _git(wt, "update-index", "--cacheinfo", f"160000,{oid_v2},vendor/libA")
        check_bump = sb.check_path_boundaries(wt, base_sha, spec)
        assert not check_bump.passed
        assert BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY in check_bump.nonwaivable_reasons
    finally:
        sb.cleanup_worktree(wt)

    # Verification fingerprint changes with `submodules` mode, NOT with machine-local mirror path
    def _make_engine(mode: SubmoduleMode, mirror_path: str) -> WorkflowEngine:
        cfg = ProjectConfig(
            project_name="sub-fp",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            submodules=mode,
            submodule_mirrors={"vendor/libA": mirror_path} if mirror_path else {},
        )
        store = RuntimeStore(tmp_path / f"rt-{mode.value}-{abs(hash(mirror_path))}.db")
        spec_store = FilesystemSpecStore(parent / "specs", repo_root=parent)
        return WorkflowEngine(
            repo_root=parent,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=GitWorktreeSandbox(parent, protected_paths=[]),
            runner=MockRunner(),
            host=LocalGitAdapter(parent, store),
        )

    eng_none = _make_engine(SubmoduleMode.NONE, "")
    eng_init_a = _make_engine(SubmoduleMode.INIT, str(bare_mirror))
    eng_init_b = _make_engine(SubmoduleMode.INIT, str(sub_src))
    eng_rec = _make_engine(SubmoduleMode.RECURSIVE, str(bare_mirror))

    head = _git(parent, "rev-parse", "HEAD")
    fp_none = eng_none.runtime.verification_fingerprint(spec, head)
    fp_init_a = eng_init_a.runtime.verification_fingerprint(spec, head)
    fp_init_b = eng_init_b.runtime.verification_fingerprint(spec, head)
    fp_rec = eng_rec.runtime.verification_fingerprint(spec, head)

    assert fp_none != fp_init_a
    assert fp_init_a != fp_rec
    assert fp_none != fp_rec
    # Machine-local mirror directory path does not break cross-host fingerprint equality
    assert fp_init_a == fp_init_b

    # Factory threads submodules & submodule_mirrors into GitWorktreeSandbox & OrcaWorktreeSandbox
    save_config(
        parent,
        ProjectConfig(
            project_name="sub-factory",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            submodules=SubmoduleMode.RECURSIVE,
        ),
    )
    local_overrides_path(parent).write_text(
        yaml.safe_dump({"submodule_mirrors": {"vendor/libA": str(bare_mirror)}}, sort_keys=False),
        encoding="utf-8",
    )
    ctx_git = resolve_workspace(parent, explicit_path=True)
    built_git = EngineFactory.build_sandbox(ctx_git)
    assert isinstance(built_git, GitWorktreeSandbox)
    assert built_git.submodules == SubmoduleMode.RECURSIVE
    assert built_git.submodule_mirrors == {"vendor/libA": str(bare_mirror)}

    save_config(
        parent,
        ProjectConfig(
            project_name="sub-factory-orca",
            default_branch="main",
            sandbox=SandboxKind.ORCA,
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            submodules=SubmoduleMode.INIT,
        ),
    )
    ctx_orca = resolve_workspace(parent, explicit_path=True)
    built_orca = EngineFactory.build_sandbox(ctx_orca)
    assert built_orca.submodules == SubmoduleMode.INIT  # type: ignore[attr-defined]
    assert built_orca.submodule_mirrors == {"vendor/libA": str(bare_mirror)}  # type: ignore[attr-defined]

    # Invalid mode raises ConfigError / WorkspaceError cleanly
    with pytest.raises(WorkspaceError, match="Invalid submodules mode"):
        GitWorktreeSandbox(parent, protected_paths=[], submodules="bogus")
    with pytest.raises(ConfigError):
        ProjectConfig.model_validate({"submodule_mirrors": {"../escape": str(bare_mirror)}})


def test_escaping_symlink_in_submodule_and_retry_rematerialization(tmp_path: Path) -> None:
    """Escaping symlinks in submodules fail closed; transient verify retry re-exports cleanly."""
    # 1. Submodule containing an escaping symlink fails closed in worktree AND archive export
    evil_sub = tmp_path / "evil-sub"
    _init_repo(evil_sub, {"ok.txt": "ok\n"})
    (evil_sub / "escape").symlink_to("../../../outside")
    _git(evil_sub, "add", "escape")
    _git(evil_sub, "commit", "-m", "add escaping symlink")
    evil_oid = _git(evil_sub, "rev-parse", "HEAD")

    evil_parent = tmp_path / "evil-parent"
    _init_repo(evil_parent, {"root.txt": "r\n"})
    evil_head = _add_gitlink(evil_parent, "vendor/evil", evil_oid, msg="pin evil")

    sb_evil = GitWorktreeSandbox(
        evil_parent,
        protected_paths=[],
        submodules=SubmoduleMode.INIT,
        submodule_mirrors={"vendor/evil": str(evil_sub)},
    )
    with pytest.raises(WorkspaceError, match="symlink"):
        sb_evil.prepare_worktree("FEAT-075-SYM", "fc/FEAT-075-sym", "main")
    with pytest.raises(WorkspaceError, match="symlink"), sb_evil._verification_checkout(evil_head):
        pass

    # 2. Transient retry re-exports submodule cleanly when attempt 1 tampers with exported dir
    good_sub = tmp_path / "good-sub"
    good_oid = _init_repo(good_sub, {"data.txt": "pristine\n"})
    good_parent = tmp_path / "good-parent"
    _init_repo(good_parent, {"root.txt": "r\n"})
    _add_gitlink(good_parent, "vendor/good", good_oid, msg="pin good")

    sb_retry = GitWorktreeSandbox(
        good_parent,
        protected_paths=[],
        verify_transient_retries=1,
        verify_retry_backoff_sec=0.0,
        submodules=SubmoduleMode.INIT,
        submodule_mirrors={"vendor/good": str(good_sub)},
    )
    marker = tmp_path / "attempt1.seen"
    wt, _ = sb_retry.prepare_worktree("FEAT-075-RETRY", "fc/FEAT-075-retry", "main")
    try:
        cmd = (
            f'if [ ! -f "{marker}" ]; then '
            f'touch "{marker}"; '
            "echo corrupted > vendor/good/data.txt; "
            'echo "npm error network ECONNRESET request to '
            'https://registry.npmjs.org/x failed" >&2; '
            "exit 1; "
            "fi; "
            'test "$(cat vendor/good/data.txt)" = "pristine" && test ! -e vendor/good/.git'
        )
        res = sb_retry.run_verify(wt, cmd)
        assert res.succeeded, res.stderr
    finally:
        sb_retry.cleanup_worktree(wt)


def test_merge_target_into_worktree_syncs_updated_and_removed_submodules(tmp_path: Path) -> None:
    """r0-f1: `merge_target_into_worktree` re-assembles updated submodules & prunes dropped ones."""
    sub_a = tmp_path / "sub-a"
    oid_a1 = _init_repo(sub_a, {"ver.txt": "a-v1\n"})
    oid_a2 = _commit_files(sub_a, {"ver.txt": "a-v2\n"}, "a-v2")
    stale_mirror_a = _make_bare_mirror(sub_a, tmp_path / "mirrors" / "a-full.git")
    oid_a3 = _commit_files(sub_a, {"ver.txt": "a-v3-unmirrored\n"}, "a-v3")

    sub_old = tmp_path / "sub-old"
    oid_old = _init_repo(sub_old, {"old.txt": "legacy\n"})

    parent = tmp_path / "parent"
    _init_repo(parent, {"app.py": "x = 1\n"})
    _add_gitlink(parent, "vendor/libA", oid_a1, msg="pin a1")
    _add_gitlink(parent, "vendor/old", oid_old, msg="pin old")

    sb = GitWorktreeSandbox(
        parent,
        protected_paths=[],
        submodules=SubmoduleMode.INIT,
        submodule_mirrors={
            "vendor/libA": str(stale_mirror_a),
            "vendor/old": str(sub_old),
        },
    )
    spec = SpecContract(
        id="FEAT-075",
        title="Allowed app edit",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        target_branch="main",
        allowed_paths=["app.py"],
        body_markdown="test",
    )

    wt, _ = sb.prepare_worktree("FEAT-075-M", "fc/FEAT-075-merge", "main")
    try:
        # Feature branch modifies app.py
        (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
        _git(wt, "add", "app.py")
        _git(wt, "commit", "-m", "feat edit")

        # Main advances vendor/libA -> oid_a2 and removes vendor/old
        _git(parent, "update-index", "--cacheinfo", f"160000,{oid_a2},vendor/libA")
        _git(parent, "rm", "--cached", "vendor/old")
        _git(parent, "commit", "-m", "main updates libA and removes old")

        merged, new_base, new_head = sb.merge_target_into_worktree(wt, "main")
        assert merged is True
        assert (wt / "vendor/libA/ver.txt").read_text(encoding="utf-8") == "a-v2\n"
        assert _git(wt / "vendor/libA", "rev-parse", "HEAD") == oid_a2
        assert not (wt / "vendor/old").exists()
        assert (
            _git(wt, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
            == ""
        )

        # Boundary check passes cleanly (zero false-positive UNSUPPORTED_GIT_ENTRY)
        boundary = sb.check_path_boundaries(wt, new_base, spec)
        assert boundary.passed, boundary.reason

        # Subsequent allowed edit + commit_all keeps oid_a2 (never reverts to stale oid_a1)
        (wt / "app.py").write_text("x = 3\n", encoding="utf-8")
        head_after = sb.commit_all(wt, "follow-up edit")
        assert head_after != new_head
        assert oid_a2 in _git(wt, "ls-tree", head_after, "vendor/libA")

        # If main advances to an OID missing from mirror, merge fails closed and rolls back cleanly
        _git(parent, "update-index", "--cacheinfo", f"160000,{oid_a3},vendor/libA")
        _git(parent, "commit", "-m", "main bumps to unmirrored oid_a3")
        with pytest.raises(WorkspaceError, match=f"Pinned submodule commit OID {oid_a3}"):
            sb.merge_target_into_worktree(wt, "main")
        assert sb.get_head_sha(wt) == head_after
        assert _git(wt / "vendor/libA", "rev-parse", "HEAD") == oid_a2
    finally:
        sb.cleanup_worktree(wt)


def test_conflict_resolution_preserves_target_gitlink_updates_and_abort_restores(
    tmp_path: Path,
) -> None:
    """r0-f2: Conflict merge syncs stage-0 submodules, blocks tamper, and restores on abort."""
    sub_a = tmp_path / "sub-a"
    oid_a1 = _init_repo(sub_a, {"ver.txt": "a-v1\n"})
    oid_a2 = _commit_files(sub_a, {"ver.txt": "a-v2\n"}, "a-v2")

    sub_old = tmp_path / "sub-old"
    oid_old = _init_repo(sub_old, {"old.txt": "legacy\n"})

    sub_new = tmp_path / "sub-new"
    oid_new = _init_repo(sub_new, {"new.txt": "added\n"})

    parent = tmp_path / "parent"
    _init_repo(parent, {"app.py": "line = 'base'\n"})
    _add_gitlink(parent, "vendor/libA", oid_a1, msg="pin a1")
    _add_gitlink(parent, "vendor/old", oid_old, msg="pin old")

    sb = GitWorktreeSandbox(
        parent,
        protected_paths=[],
        submodules=SubmoduleMode.INIT,
        submodule_mirrors={
            "vendor/libA": str(sub_a),
            "vendor/old": str(sub_old),
            "vendor/new": str(sub_new),
        },
    )
    spec = SpecContract(
        id="FEAT-075",
        title="Resolve app.py conflict",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        target_branch="main",
        allowed_paths=["app.py"],
        body_markdown="test",
    )

    wt, _ = sb.prepare_worktree("FEAT-075-C", "fc/FEAT-075-conflict", "main")
    try:
        # Feature branch modifies app.py
        (wt / "app.py").write_text("line = 'ours'\n", encoding="utf-8")
        _git(wt, "add", "app.py")
        _git(wt, "commit", "-m", "ours app edit")
        head_sha = sb.get_head_sha(wt)

        # Target branch conflicts on app.py AND advances vendor/libA, removes vendor/old, adds new
        (parent / "app.py").write_text("line = 'theirs'\n", encoding="utf-8")
        _git(parent, "add", "app.py")
        _git(parent, "update-index", "--cacheinfo", f"160000,{oid_a2},vendor/libA")
        _git(parent, "rm", "--cached", "vendor/old")
        (parent / "vendor/new").mkdir(parents=True, exist_ok=True)
        _git(parent, "update-index", "--add", "--cacheinfo", f"160000,{oid_new},vendor/new")
        _git(parent, "commit", "-m", "theirs conflict + submodule updates")
        target_sha = _git(parent, "rev-parse", "HEAD")

        # 1. Start conflict merge -> submodules reflect stage-0 target updates
        started = sb.begin_conflict_merge(wt, target_sha, head_sha)
        assert started.status == "conflict" and started.active_merge is not None
        active = started.active_merge
        assert (wt / "vendor/libA/ver.txt").read_text(encoding="utf-8") == "a-v2\n"
        assert _git(wt / "vendor/libA", "rev-parse", "HEAD") == oid_a2
        assert (wt / "vendor/new/new.txt").read_text(encoding="utf-8") == "added\n"
        assert not (wt / "vendor/old").exists()

        # 2. If agent tampers with a file inside assembled submodule, staging fails closed
        (wt / "app.py").write_text("line = 'ours+theirs'\n", encoding="utf-8")
        (wt / "vendor/libA/ver.txt").write_text("tampered\n", encoding="utf-8")
        tamper_res = sb.validate_and_stage_conflict_resolution(active, spec)
        assert not tamper_res.ok
        assert tamper_res.path_boundary_violation is True
        assert tamper_res.boundary_check is not None
        assert (
            BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY
            in tamper_res.boundary_check.nonwaivable_reasons
        )

        # 3. Abort restores head_sha's submodules (libA->oid_a1, old restored, new removed)
        assert sb.abort_conflict_merge(active) is True
        assert (wt / "vendor/libA/ver.txt").read_text(encoding="utf-8") == "a-v1\n"
        assert _git(wt / "vendor/libA", "rev-parse", "HEAD") == oid_a1
        assert (wt / "vendor/old/old.txt").read_text(encoding="utf-8") == "legacy\n"
        assert not (wt / "vendor/new").exists()
        assert (
            _git(wt, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
            == ""
        )

        # 4. Restart conflict merge, resolve cleanly, stage, and commit -> preserves oid_a2 & new
        started2 = sb.begin_conflict_merge(wt, target_sha, head_sha)
        assert started2.status == "conflict" and started2.active_merge is not None
        active2 = started2.active_merge
        (wt / "app.py").write_text("line = 'resolved'\n", encoding="utf-8")
        staged = sb.validate_and_stage_conflict_resolution(active2, spec)
        assert staged.ok, staged.reason
        assert staged.tree_oid is not None

        committed = sb.commit_conflict_merge(
            active2, expected_tree_oid=staged.tree_oid, message="resolve conflict"
        )
        assert committed.ok and committed.head_sha is not None
        assert oid_a2 in _git(wt, "ls-tree", committed.head_sha, "vendor/libA")
        assert oid_new in _git(wt, "ls-tree", committed.head_sha, "vendor/new")
        assert _git(wt, "ls-tree", committed.head_sha, "vendor/old") == ""
        assert not (wt / "vendor/old").exists()
        assert (
            _git(wt, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
            == ""
        )
        post_check = sb.check_path_boundaries(wt, target_sha, spec)
        assert post_check.passed, post_check.reason
    finally:
        sb.cleanup_worktree(wt)
