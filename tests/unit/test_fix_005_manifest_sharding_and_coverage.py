"""Tests for pinned diff manifests, Pinned-Ref inspection protocol, and fail-closed gates."""

from __future__ import annotations

from pathlib import Path

import pytest
from forgecruise.config import ReviewPolicyConfig, load_config
from forgecruise.engine.workflow import WorkflowEngine
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    DiffManifestEntry,
    FindingSeverity,
    FindingVerificationVerdict,
    Lesson,
    NeedsHumanGate,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.review import ReviewOrchestrator
from forgecruise.runners._protocol import (
    LARGE_DIFF_SUBAGENT_FILE_THRESHOLD,
    LARGE_DIFF_SUBAGENT_LINE_THRESHOLD,
    build_review_prompt,
)
from forgecruise.runners.mock import MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox, WorkspaceError


def _spec(
    *,
    spec_id: str = "FIX-005",
    allowed_paths: list[str] | None = None,
    authorized_protected_paths: list[str] | None = None,
) -> SpecContract:
    return SpecContract(
        id=spec_id,
        slug="pinned-ref-manifest-and-scope",
        title="Pinned diff manifest, repo inspection protocol, and fail-closed gates",
        kind=SpecKind.FIX,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=False,
        allowed_paths=allowed_paths if allowed_paths is not None else [],
        authorized_protected_paths=authorized_protected_paths or [],
        verify_cmd="true",
        body_markdown="## Goal\nInspect committed and dirty candidates accurately.\n",
    )


# ---------------------------------------------------------------------------
# 1. Pinned Hook-Disabled `--no-renames -z` Diff Manifest (`--raw` + `--numstat`)
# ---------------------------------------------------------------------------


def test_pinned_diff_manifest_rename_delete_unicode_case_only_binary_and_working_tree(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, _base_sha = sandbox.prepare_worktree("FIX-005", "fc/FIX-005-manifest", "main")
    try:
        (wt / "app" / "old_name.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
        (wt / "app" / "to_delete.py").write_text("OBSOLETE = True\n", encoding="utf-8")
        (wt / "app" / "casefile.py").write_text("CASE = 1\n", encoding="utf-8")
        (wt / "app" / "run.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        sha1 = sandbox.commit_all(wt, "feat: baseline files")

        # Perform rename, deletion, case-only rename, Unicode path, executable mode, and binary
        (wt / "app" / "old_name.py").rename(wt / "app" / "new_name.py")
        (wt / "app" / "to_delete.py").unlink()
        (wt / "app" / "casefile.py").rename(wt / "app" / "CaseFile.py")
        (wt / "app" / "run.sh").chmod(0o755)
        unicode_file = wt / "app" / "模块" / "café 数据.py"
        unicode_file.parent.mkdir(parents=True, exist_ok=True)
        unicode_file.write_text("TITLE = '中文 🚀'\n", encoding="utf-8")
        (wt / "app" / "blob.bin").write_bytes(b"\x00\x01\x02\xff" * 64)
        sha2 = sandbox.commit_all(wt, "feat: rename delete unicode case binary")

        manifest = sandbox.get_diff_manifest(wt, sha1, sha2)
        by_path = {entry.path: entry for entry in manifest}

        # Rename preserves BOTH deleted old path and added new path under --no-renames
        assert by_path["app/old_name.py"].change_kind == "D"
        assert by_path["app/new_name.py"].change_kind == "A"
        assert by_path["app/new_name.py"].added_lines == 2
        assert by_path["app/new_name.py"].deleted_lines == 0
        # Deletion preserves old_mode -> 000000
        assert by_path["app/to_delete.py"].change_kind == "D"
        assert by_path["app/to_delete.py"].old_mode == "100644"
        assert by_path["app/to_delete.py"].new_mode == "000000"
        assert by_path["app/to_delete.py"].deleted_lines == 1
        # Case-only rename keeps both exact-case paths distinct
        assert by_path["app/casefile.py"].change_kind == "D"
        assert by_path["app/CaseFile.py"].change_kind == "A"
        # Mode change recorded accurately
        assert by_path["app/run.sh"].change_kind == "M"
        assert by_path["app/run.sh"].old_mode == "100644"
        assert by_path["app/run.sh"].new_mode == "100755"
        # Unicode path preserved unquoted via -c core.quotePath=false -z
        assert "app/模块/café 数据.py" in by_path
        assert by_path["app/模块/café 数据.py"].is_binary is False
        assert by_path["app/模块/café 数据.py"].added_lines == 1
        assert by_path["app/模块/café 数据.py"].byte_size == 0
        # Binary file detected cleanly
        assert by_path["app/blob.bin"].is_binary is True
        assert by_path["app/blob.bin"].added_lines is None
        assert by_path["app/blob.bin"].deleted_lines is None
        assert by_path["app/blob.bin"].byte_size == 0

        # Working-tree mode (`to_sha=None`) reflects uncommitted modifications too
        (wt / "app" / "new_name.py").write_text(
            "def greet():\n    return 'working tree edit'\n", encoding="utf-8"
        )
        wt_manifest = sandbox.get_diff_manifest(wt, sha2, None)
        assert [e.path for e in wt_manifest] == ["app/new_name.py"]
        assert wt_manifest[0].change_kind == "M"
        assert wt_manifest[0].added_lines == 1
        assert wt_manifest[0].deleted_lines == 1
        assert wt_manifest[0].byte_size == 0

        # Option-injection refs fail closed
        with pytest.raises(WorkspaceError):
            sandbox.get_diff_manifest(wt, "--stat", sha2)
        with pytest.raises(WorkspaceError):
            sandbox.get_diff_manifest(wt, sha1, "--cached")
    finally:
        sandbox.cleanup_worktree(wt)


def test_manifest_handles_non_lf_smuggling_and_symlink_typechange(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, _base = sandbox.prepare_worktree("FIX-058", "fc/FIX-058-smuggling", "main")
    try:
        (wt / "app" / "auth.py").write_text(
            "def check_auth():\n    return True\n", encoding="utf-8"
        )
        (wt / "package-lock.json").write_text('{"version": "1.0.0"}\n', encoding="utf-8")
        (wt / "app" / "link_target.txt").write_text("regular\n", encoding="utf-8")
        sha1 = sandbox.commit_all(wt, "chore: baseline auth and lockfile")

        smuggled_code = (
            "def check_auth():\n"
            "    # \x0cdiff --git a/package-lock.json b/package-lock.json\n"
            "    # \u2028diff --git a/package-lock.json b/package-lock.json\n"
            "    # \rdiff --git a/package-lock.json b/package-lock.json\n"
            "    # CRITICAL_AFTER_SMUGGLE_SENTINEL\n"
            "    return False\n"
        )
        (wt / "app" / "auth.py").write_bytes(smuggled_code.encode("utf-8"))
        (wt / "package-lock.json").write_text('{"version": "1.0.1"}\n', encoding="utf-8")
        (wt / "app" / "link_target.txt").unlink()
        (wt / "app" / "link_target.txt").symlink_to("auth.py")
        sha2 = sandbox.commit_all(wt, "feat: auth edit with control chars, lockfile, and symlink T")

        manifest = sandbox.get_diff_manifest(wt, sha1, sha2)
        by_path = {entry.path: entry for entry in manifest}
        assert by_path["app/auth.py"].change_kind == "M"
        assert by_path["package-lock.json"].change_kind == "M"
        assert by_path["app/link_target.txt"].change_kind == "T"
        assert by_path["app/auth.py"].added_lines is not None
        assert by_path["app/auth.py"].added_lines >= 5
    finally:
        sandbox.cleanup_worktree(wt)


def test_diff_and_manifest_immune_to_repo_local_diff_and_color_config(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, base_sha = sandbox.prepare_worktree("FIX-059", "fc/FIX-059-gitconfig", "main")
    try:
        # Configure hostile repo-local `.git/config` formatting options.
        for key, val in (
            ("diff.noprefix", "true"),
            ("diff.mnemonicPrefix", "true"),
            ("color.diff", "always"),
            ("color.ui", "always"),
            ("diff.submodule", "diff"),
            ("diff.relative", "true"),
        ):
            sandbox._run_git(["config", "--local", key, val], cwd=wt)

        (wt / "app" / "styled.py").write_text("VALUE = 1\n", encoding="utf-8")
        sha1 = sandbox.commit_all(wt, "feat: add styled.py")

        # Pinned SHA-to-SHA manifest + get_diff_between
        pinned_manifest = sandbox.get_diff_manifest(wt, base_sha, sha1)
        assert [e.path for e in pinned_manifest] == ["app/styled.py"]
        assert pinned_manifest[0].change_kind == "A"
        assert pinned_manifest[0].added_lines == 1
        assert pinned_manifest[0].deleted_lines == 0
        assert pinned_manifest[0].byte_size == 0

        between_diff, between_files = sandbox.get_diff_between(wt, base_sha, sha1)
        assert between_files == ["app/styled.py"]
        assert "\x1b[" not in between_diff
        assert between_diff.startswith("diff --git a/app/styled.py b/app/styled.py\n")

        # Working-tree mode (`to_sha=None`)
        (wt / "app" / "styled.py").write_text("VALUE = 2\n", encoding="utf-8")
        wt_manifest = sandbox.get_diff_manifest(wt, sha1, None)
        assert [e.path for e in wt_manifest] == ["app/styled.py"]
        assert wt_manifest[0].change_kind == "M"
        assert wt_manifest[0].added_lines == 1
        assert wt_manifest[0].deleted_lines == 1
        assert wt_manifest[0].byte_size == 0

        wt_diff = sandbox.get_diff(wt, sha1)
        assert "\x1b[" not in wt_diff
        assert wt_diff.startswith("diff --git a/app/styled.py b/app/styled.py\n")
    finally:
        sandbox.cleanup_worktree(wt)


# ---------------------------------------------------------------------------
# 2. Pinned-Ref >512 KiB Review, Fail-Closed WorkspaceError, Scope & Skeptic
# ---------------------------------------------------------------------------


def test_pinned_ref_large_diff_over_512kib_succeeds_without_sharding_or_false_incomplete(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    spec = _spec(allowed_paths=["app/"])
    wt, base_sha = sandbox.prepare_worktree(spec.id, "fc/FIX-005-large", "main")
    try:
        for idx in range(4):
            body = "\n".join(f"ITEM_{idx}_{i:05d} = '{'q' * 80}'" for i in range(1800)) + "\n"
            (wt / "app" / f"module_{idx}.py").write_text(body, encoding="utf-8")
        head_sha = sandbox.commit_all(wt, "feat: >512 KiB multi-file commit")
        diff_text = sandbox.get_diff(wt, base_sha)
        assert len(diff_text.encode("utf-8")) > 512 * 1024

        runner = MockRunner()
        orch = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner,
            policy=ReviewPolicyConfig(skeptic_verifier_mode="off"),
        )
        res = orch.execute_review(
            run_id="run-512k",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=[f"app/module_{idx}.py" for idx in range(4)],
        )
        assert res.completion_status == ReviewCompletionStatus.COMPLETE
        assert res.passed is True
        assert res.tier1_truncated_bytes == 0
        assert res.truncated_files == []
        assert len(runner.review_calls) == 1
        req = runner.review_calls[0]
        assert req.review_mode == ReviewMode.DISCOVERY
        assert req.include_working_tree is False
        assert len(req.diff_manifest) == 4
        prompt = build_review_prompt(req, allow_shell_inspection=True)
        assert len(prompt.encode("utf-8")) < 16 * 1024
        assert f"- Base SHA: `{base_sha}`" in prompt
        assert f"- Head SHA: `{head_sha}`" in prompt
        assert "Committed two-SHA candidate" in prompt
        assert "ITEM_0_00000" not in prompt
    finally:
        sandbox.cleanup_worktree(wt)


def test_orchestrator_workspace_error_propagates_fail_closed_for_manifest_and_working_tree(
    temp_repo: Path,
) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    spec = _spec(allowed_paths=["app/"])
    wt, base_sha = sandbox.prepare_worktree("FIX-060", "fc/FIX-060-ws-err", "main")
    try:
        (wt / "app" / "ok.py").write_text("OK = 1\n", encoding="utf-8")
        head_sha = sandbox.commit_all(wt, "feat: ok")
        diff_text = sandbox.get_diff(wt, base_sha)

        # 1. Invalid pinned ref raises WorkspaceError fail-closed (never silently empty manifest)
        orch = ReviewOrchestrator(sandbox=sandbox, runner=MockRunner())
        with pytest.raises(WorkspaceError):
            orch.execute_review(
                run_id="run-bad-ref",
                spec=spec,
                worktree_path=wt,
                base_sha=base_sha,
                head_sha="--cached",
                round_num=0,
                diff_text=diff_text,
                changed_files=["app/ok.py"],
                include_working_tree=False,
            )

        # 2. Failure inside inspect_working_tree_changes propagates WorkspaceError fail-closed
        class _FailingWorkingTreeSandbox(GitWorktreeSandbox):
            def inspect_working_tree_changes(self, worktree_path: Path) -> tuple[bool, list[str]]:
                _ = worktree_path
                raise WorkspaceError("simulated git status failure")

        failing_sandbox = _FailingWorkingTreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
        orch_wt = ReviewOrchestrator(sandbox=failing_sandbox, runner=MockRunner())
        with pytest.raises(WorkspaceError, match="simulated git status failure"):
            orch_wt.execute_review(
                run_id="run-wt-fail",
                spec=spec,
                worktree_path=wt,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=0,
                diff_text=diff_text,
                changed_files=["app/ok.py"],
                include_working_tree=True,
            )
        # Default include_working_tree=None stays strictly in committed two-SHA mode
        # without touching dirty working-tree inspection.
        committed_res = orch_wt.execute_review(
            run_id="run-wt-default-committed",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/ok.py"],
            include_working_tree=None,
        )
        assert committed_res.passed is True
    finally:
        sandbox.cleanup_worktree(wt)


def test_skeptic_pass_preserves_committed_and_dirty_working_tree_scope(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    spec = _spec(spec_id="FIX-061", allowed_paths=["app/"])
    wt, base_sha = sandbox.prepare_worktree(spec.id, "fc/FIX-061-skeptic-scope", "main")
    try:
        (wt / "app" / "calc.py").write_text("VAL = 1\n", encoding="utf-8")
        head_sha = sandbox.commit_all(wt, "feat: add calc")
        diff_text = sandbox.get_diff(wt, base_sha)

        class _CapturingSkepticRunner:
            def __init__(self) -> None:
                self.calls: list[ReviewRequest] = []
                self.model = "reviewer-a"
                self.runner_kind = "codex"

            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                _ = (request, lessons)
                return CodingResult(summary="noop")

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                self.calls.append(request)
                if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
                    return ReviewResult(
                        summary="Confirmed",
                        verdicts=[
                            FindingVerificationVerdict(
                                finding_id=f.id,
                                confirmed=True,
                                rationale="Confirmed against pinned code.",
                            )
                            for f in request.prior_findings
                        ],
                    )
                return ReviewResult(
                    summary="Found 1 blocker",
                    findings=[
                        ReviewFinding(
                            id=f"{request.run_id}-r{request.round_num}-f1",
                            run_id=request.run_id,
                            round_num=request.round_num,
                            severity=FindingSeverity.MAJOR,
                            category="correctness",
                            file_path="app/calc.py",
                            line=1,
                            title="VAL is hardcoded",
                            detail="Check app/calc.py:1.",
                        )
                    ],
                )

        # Case 1: Clean committed two-SHA review where HEAD == head_sha
        # -> skeptic_request MUST keep include_working_tree=False!
        runner_clean = _CapturingSkepticRunner()
        orch_clean = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner_clean,
            policy=ReviewPolicyConfig(
                skeptic_verifier_mode="auto",
                skeptic_verifier_model="verifier-b",
            ),
        )
        res_clean = orch_clean.execute_review(
            run_id="run-sk-clean",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/calc.py"],
        )
        assert res_clean.passed is False
        assert [c.review_mode for c in runner_clean.calls] == [
            ReviewMode.DISCOVERY,
            ReviewMode.SKEPTIC_VERIFY,
        ]
        sk_clean = runner_clean.calls[1]
        assert sk_clean.include_working_tree is False
        assert sk_clean.untracked_files == []
        sk_clean_prompt = build_review_prompt(sk_clean, allow_shell_inspection=True)
        assert "Committed two-SHA candidate" in sk_clean_prompt
        assert "Dirty working-tree review" not in sk_clean_prompt
        assert f"{base_sha} {head_sha} -- <path>" in sk_clean_prompt

        # Case 2: Explicit include_working_tree=False on a dirty worktree with HEAD == head_sha
        # -> committed review fails closed as INCOMPLETE without dispatching reviewer!
        (wt / "app" / "calc.py").write_text("VAL = 999  # uncommitted edit\n", encoding="utf-8")
        (wt / "app" / "untracked_note.py").write_text("NOTE = 1\n", encoding="utf-8")
        runner_explicit_false = _CapturingSkepticRunner()
        orch_false = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner_explicit_false,
            policy=ReviewPolicyConfig(
                skeptic_verifier_mode="auto",
                skeptic_verifier_model="verifier-b",
            ),
        )
        res_false = orch_false.execute_review(
            run_id="run-sk-false",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/calc.py"],
            include_working_tree=False,
        )
        assert res_false.completion_status == ReviewCompletionStatus.INCOMPLETE
        assert res_false.passed is False
        assert runner_explicit_false.calls == []

        # Case 3: Genuine dirty working-tree review (`include_working_tree=True`)
        # -> skeptic_request preserves include_working_tree=True AND untracked_files!
        runner_dirty = _CapturingSkepticRunner()
        orch_dirty = ReviewOrchestrator(
            sandbox=sandbox,
            runner=runner_dirty,
            policy=ReviewPolicyConfig(
                skeptic_verifier_mode="auto",
                skeptic_verifier_model="verifier-b",
            ),
        )
        orch_dirty.execute_review(
            run_id="run-sk-dirty",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=sandbox.get_diff(wt, base_sha),
            changed_files=["app/calc.py", "app/untracked_note.py"],
            include_working_tree=True,
        )
        sk_dirty = runner_dirty.calls[1]
        assert sk_dirty.include_working_tree is True
        assert sk_dirty.untracked_files == ["app/untracked_note.py"]
        sk_dirty_prompt = build_review_prompt(sk_dirty, allow_shell_inspection=True)
        assert "Dirty working-tree review" in sk_dirty_prompt
        assert "app/untracked_note.py" in sk_dirty_prompt
    finally:
        sandbox.cleanup_worktree(wt)


def test_workflow_runner_declared_incomplete_trips_gate3_fail_closed(temp_repo: Path) -> None:
    cfg = load_config(temp_repo).model_copy(
        update={"review_policy": ReviewPolicyConfig(skeptic_verifier_mode="off")}
    )
    spec = _spec(spec_id="FIX-055", allowed_paths=["app/"])
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec_store.save_spec(spec)

    runner = MockRunner(
        {
            spec.id: MockScenario(
                initial_files={"app/big.py": "VAL = 1\n"},
                review_handler=lambda _req: ReviewResult(
                    summary="Could not inspect app/big.py",
                    findings=[],
                    completion_status=ReviewCompletionStatus.INCOMPLETE,
                    incomplete_reason="Runner declared missing coverage on app/big.py",
                ),
            )
        }
    )

    with RuntimeStore(temp_repo / ".forgecruise" / "state" / "runtime.db") as store:
        sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
        host = LocalGitAdapter(temp_repo, store)
        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=runner,
            host=host,
        )
        run = engine.execute_spec(spec)
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "Runner declared missing coverage" in run.status_reason


def test_cli_cmd_review_dirty_worktree_inspects_uncommitted_and_untracked_files(
    temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib
    import json

    from typer.testing import CliRunner

    cli_mod = importlib.import_module("forgecruise.cli.main")
    cli_spec_mod = importlib.import_module("forgecruise.cli.spec")

    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec = _spec(spec_id="FIX-062", allowed_paths=["app/"])
    spec_store.save_spec(spec)

    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, _base_sha = sandbox.prepare_worktree(spec.id, "fc/FIX-062-dirty-cli", "main")
    try:
        (wt / "app" / "service.py").write_text(
            "def greet(name: str) -> str:\n    return f'dirty {name}'\n",
            encoding="utf-8",
        )
        (wt / "app" / "untracked_draft.py").write_text("DRAFT = True\n", encoding="utf-8")

        captured: list[ReviewRequest] = []
        mock_runner = MockRunner(
            {
                spec.id: MockScenario(
                    review_handler=lambda req: (
                        captured.append(req) or ReviewResult(summary="Dirty tree inspected")
                    )
                )
            }
        )
        monkeypatch.setattr(cli_spec_mod, "build_runner", lambda *_a, **_kw: mock_runner)

        res = CliRunner().invoke(
            cli_mod.app,
            [
                "review",
                spec.id,
                "--worktree",
                str(wt),
                "--path",
                str(temp_repo),
                "--runner",
                "mock",
                "--json",
            ],
        )
        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert payload["passed"] is True
        assert len(captured) == 1
        req = captured[0]
        assert req.include_working_tree is True
        assert "app/untracked_draft.py" in req.untracked_files
        assert "app/service.py" in [e.path for e in req.diff_manifest]
        prompt = build_review_prompt(req, allow_shell_inspection=True)
        assert "Dirty working-tree review" in prompt
        assert "app/untracked_draft.py" in prompt

        spec_store.save_spec(spec.model_copy(update={"allowed_paths": ["app/", "specs/lessons/"]}))
        lesson_dir = wt / "specs/lessons"
        lesson_dir.mkdir(parents=True, exist_ok=True)
        (lesson_dir / "LES-001.yaml").write_text("guidance: hidden")
        blocked = CliRunner().invoke(
            cli_mod.app,
            [
                "review",
                spec.id,
                "--worktree",
                str(wt),
                "--path",
                str(temp_repo),
                "--runner",
                "mock",
                "--json",
            ],
        )
        assert blocked.exit_code != 0 and "specs/lessons" in blocked.output
        assert len(captured) == 1
    finally:
        sandbox.cleanup_worktree(wt)


def test_malformed_incomplete_reason_and_toolless_dirty_patch_safety(
    tmp_path: Path,
) -> None:
    from forgecruise.runners._protocol import (
        RunnerExecutionError,
        parse_review_verdict,
        write_toolless_review_patch,
    )

    with pytest.raises(RunnerExecutionError, match="incomplete_reason"):
        parse_review_verdict(
            '{"summary": "ok", "findings": [], "incomplete_reason": ["unreadable"]}',
            run_id="r1",
            round_num=0,
        )
    with pytest.raises(RunnerExecutionError, match="coverage_complete"):
        parse_review_verdict(
            '{"summary": "ok", "findings": [], "coverage_complete": null}',
            run_id="r1",
            round_num=0,
        )
    with pytest.raises(RunnerExecutionError, match="incomplete"):
        parse_review_verdict(
            '{"summary": "ok", "findings": [], "incomplete": null}',
            run_id="r1",
            round_num=0,
        )

    wt = tmp_path / "wt"
    (wt / "app").mkdir(parents=True)
    (wt / "app" / "new_file.py").write_text("VALUE = 42\n", encoding="utf-8")
    spec = _spec(spec_id="FIX-063", allowed_paths=["app/"])

    req_ok = ReviewRequest(
        run_id="r1",
        spec=spec,
        worktree_path=wt,
        base_sha="a" * 40,
        head_sha="b" * 40,
        round_num=0,
        diff_text="",
        changed_files=["app/new_file.py"],
        include_working_tree=True,
        untracked_files=["app/new_file.py"],
    )
    patch_path, incomplete = write_toolless_review_patch(req_ok)
    assert incomplete is None
    assert patch_path is not None
    try:
        text = patch_path.read_text(encoding="utf-8")
        assert "+++ b/app/new_file.py" in text
        assert "+VALUE = 42" in text
    finally:
        patch_path.unlink()

    outside = tmp_path / "outside.txt"
    outside.write_text("SECRET_HOST_DATA\n", encoding="utf-8")
    (wt / "app" / "escape_link.py").symlink_to(outside)
    req_bad = req_ok.model_copy(update={"untracked_files": ["app/escape_link.py"]})
    patch_bad, incomplete_bad = write_toolless_review_patch(req_bad)
    assert patch_bad is None
    assert incomplete_bad is not None
    assert "symlink" in incomplete_bad.lower()


def test_cli_cmd_review_rejects_unsafe_symlink_and_pins_base_ref(
    temp_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib
    import json

    from typer.testing import CliRunner

    cli_mod = importlib.import_module("forgecruise.cli.main")
    cli_spec_mod = importlib.import_module("forgecruise.cli.spec")

    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec = _spec(spec_id="FIX-064", allowed_paths=["app/"])
    spec_store.save_spec(spec)

    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, _base_sha = sandbox.prepare_worktree(spec.id, "fc/FIX-064-pin-and-symlink", "main")
    try:
        # 1. Mutable --base-sha ref ("main") must be resolved to full 40-char commit OID
        (wt / "app" / "service.py").write_text(
            "def greet(name: str) -> str:\n    return f'pinned {name}'\n",
            encoding="utf-8",
        )
        captured: list[ReviewRequest] = []
        mock_runner = MockRunner(
            {
                spec.id: MockScenario(
                    review_handler=lambda req: captured.append(req) or ReviewResult(summary="Clean")
                )
            }
        )
        monkeypatch.setattr(cli_spec_mod, "build_runner", lambda *_a, **_kw: mock_runner)

        res_ok = CliRunner().invoke(
            cli_mod.app,
            [
                "review",
                spec.id,
                "--worktree",
                str(wt),
                "--base-sha",
                "main",
                "--path",
                str(temp_repo),
                "--runner",
                "mock",
                "--json",
            ],
        )
        assert res_ok.exit_code == 0, res_ok.output
        assert len(captured) == 1
        assert len(captured[0].base_sha) == 40
        assert captured[0].base_sha != "main"

        # 2. Escaping untracked symlink must fail closed BEFORE reviewer dispatch
        outside = tmp_path / "host_secret.txt"
        outside.write_text("TOP_SECRET\n", encoding="utf-8")
        (wt / "app" / "escape.py").symlink_to(outside)
        captured.clear()
        res_bad = CliRunner().invoke(
            cli_mod.app,
            [
                "review",
                spec.id,
                "--worktree",
                str(wt),
                "--path",
                str(temp_repo),
                "--runner",
                "mock",
                "--json",
            ],
        )
        assert res_bad.exit_code == 1
        assert len(captured) == 0
        assert json.loads(res_bad.stdout)["ok"] is False
    finally:
        sandbox.cleanup_worktree(wt)


def test_committed_review_never_auto_switches_to_dirty_tree(temp_repo: Path) -> None:
    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(temp_repo / "specs", repo_root=temp_repo)
    spec = _spec(spec_id="FIX-065", allowed_paths=["app/"])
    spec_store.save_spec(spec)

    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    wt, base_sha = sandbox.prepare_worktree(spec.id, "fc/FIX-065-no-auto-dirty", "main")
    try:
        (wt / "app" / "service.py").write_text(
            "def greet(name: str) -> str:\n    return f'committed {name}'\n",
            encoding="utf-8",
        )
        head_sha = sandbox.commit_all(wt, "feat: committed change")
        # Introduce uncommitted edit on disk after commit
        (wt / "app" / "service.py").write_text(
            "def greet(name: str) -> str:\n    return f'uncommitted mask {name}'\n",
            encoding="utf-8",
        )
        captured: list[ReviewRequest] = []
        orchestrator = ReviewOrchestrator(
            sandbox=sandbox,
            runner=MockRunner(
                {
                    spec.id: MockScenario(
                        review_handler=lambda req: (
                            captured.append(req) or ReviewResult(summary="Committed only")
                        )
                    )
                }
            ),
        )
        orchestrator.execute_review(
            run_id="run-no-auto-dirty",
            spec=spec,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text="",
            changed_files=["app/service.py"],
        )
        assert len(captured) == 1
        assert captured[0].include_working_tree is False
        assert captured[0].untracked_files == []
    finally:
        sandbox.cleanup_worktree(wt)


# ---------------------------------------------------------------------------
# 3. FIX-037: Large-Diff Partitioned Read-Only Subagent Protocol
# ---------------------------------------------------------------------------

_LARGE_DIFF_HEADING = "## Large-Diff Partitioned Inspection & Read-Only Subagent Protocol"


def _manifest_entries(
    count: int,
    *,
    prefix: str = "app/mod",
    added_lines: int | None = 10,
    deleted_lines: int | None = 2,
    is_binary: bool = False,
) -> list[DiffManifestEntry]:
    return [
        DiffManifestEntry(
            path=f"{prefix}_{idx:03d}.py",
            change_kind="M",
            old_mode="100644",
            new_mode="100644",
            is_binary=is_binary,
            added_lines=added_lines,
            deleted_lines=deleted_lines,
        )
        for idx in range(count)
    ]


def _review_request(
    tmp_path: Path,
    *,
    review_mode: ReviewMode = ReviewMode.DISCOVERY,
    diff_manifest: list[DiffManifestEntry] | None = None,
    changed_files: list[str] | None = None,
    delta_diff_manifest: list[DiffManifestEntry] | None = None,
    delta_changed_files: list[str] | None = None,
    untracked_files: list[str] | None = None,
    include_working_tree: bool = False,
    scoped_followup: bool | None = None,
    round_num: int = 0,
    prev_head_sha: str | None = None,
) -> ReviewRequest:
    kwargs: dict[str, object] = {
        "run_id": "run-fix-037",
        "spec": _spec(spec_id="FIX-037", allowed_paths=["app/"]),
        "worktree_path": tmp_path,
        "base_sha": "a" * 40,
        "head_sha": "b" * 40,
        "round_num": round_num,
        "review_mode": review_mode,
        "diff_manifest": diff_manifest or [],
        "changed_files": changed_files or [],
        "delta_diff_manifest": delta_diff_manifest or [],
        "delta_changed_files": delta_changed_files or [],
        "untracked_files": untracked_files or [],
        "include_working_tree": include_working_tree,
        "prev_head_sha": prev_head_sha,
    }
    if scoped_followup is not None:
        kwargs["scoped_followup"] = scoped_followup
    return ReviewRequest(**kwargs)  # type: ignore[arg-type]


def test_large_diff_subagent_protocol_thresholds_and_gating(tmp_path: Path) -> None:
    assert LARGE_DIFF_SUBAGENT_FILE_THRESHOLD == 25
    assert LARGE_DIFF_SUBAGENT_LINE_THRESHOLD == 5000

    # Normal-sized diff (24 files, 4999 lines) omits protocol.
    below_req = _review_request(
        tmp_path,
        diff_manifest=[
            *_manifest_entries(23, added_lines=100, deleted_lines=100),
            DiffManifestEntry(
                path="app/mod_023.py",
                change_kind="M",
                added_lines=399,
                deleted_lines=0,
            ),
        ],
    )
    assert _LARGE_DIFF_HEADING not in build_review_prompt(below_req, allow_shell_inspection=True)

    # Tool-less review omits protocol even when far above both thresholds.
    large_req = _review_request(
        tmp_path,
        diff_manifest=_manifest_entries(30, added_lines=300, deleted_lines=100),
    )
    assert _LARGE_DIFF_HEADING not in build_review_prompt(large_req, allow_shell_inspection=False)

    # Non-DISCOVERY ReviewMode variants omit protocol even with shell inspection enabled.
    for mode in (
        ReviewMode.SKEPTIC_VERIFY,
        ReviewMode.LEDGER_AUDIT,
        ReviewMode.FULL,
        ReviewMode.DELTA_VERIFY,
        ReviewMode.DELTA_ATTACK,
        ReviewMode.SHARD,
        ReviewMode.FINAL_BLOCKER_AUDIT,
    ):
        mode_req = _review_request(
            tmp_path,
            review_mode=mode,
            diff_manifest=_manifest_entries(30, added_lines=300, deleted_lines=100),
            delta_diff_manifest=_manifest_entries(30, added_lines=300, deleted_lines=100),
            prev_head_sha="c" * 40,
            round_num=1,
        )
        assert _LARGE_DIFF_HEADING not in build_review_prompt(mode_req, allow_shell_inspection=True)


def test_large_diff_subagent_protocol_file_boundaries_and_deduplication(tmp_path: Path) -> None:
    # 1. Manifest path count: 24 vs 25.
    req_24 = _review_request(tmp_path, diff_manifest=_manifest_entries(24))
    req_25 = _review_request(tmp_path, diff_manifest=_manifest_entries(25))
    assert _LARGE_DIFF_HEADING not in build_review_prompt(req_24, allow_shell_inspection=True)
    prompt_25 = build_review_prompt(req_25, allow_shell_inspection=True)
    assert _LARGE_DIFF_HEADING in prompt_25
    assert "25 files, 300 changed lines" in prompt_25

    # 2. Fallback changed_files when manifest is empty: 24 vs 25 (and omits 0 changed lines).
    fallback_24 = _review_request(tmp_path, changed_files=[f"app/fb_{i:02d}.py" for i in range(24)])
    fallback_25 = _review_request(tmp_path, changed_files=[f"app/fb_{i:02d}.py" for i in range(25)])
    assert _LARGE_DIFF_HEADING not in build_review_prompt(fallback_24, allow_shell_inspection=True)
    prompt_fb_25 = build_review_prompt(fallback_25, allow_shell_inspection=True)
    assert _LARGE_DIFF_HEADING in prompt_fb_25
    assert "(25 files)" in prompt_fb_25
    assert "changed lines" not in prompt_fb_25

    # 3. Untracked files in dirty-tree mode: 24 vs 25, and ignored when include_working_tree=False.
    dirty_24 = _review_request(
        tmp_path,
        include_working_tree=True,
        diff_manifest=_manifest_entries(20),
        untracked_files=[f"app/untracked_{i:02d}.py" for i in range(4)],
    )
    dirty_25 = _review_request(
        tmp_path,
        include_working_tree=True,
        diff_manifest=_manifest_entries(20),
        untracked_files=[f"app/untracked_{i:02d}.py" for i in range(5)],
    )
    committed_with_untracked = _review_request(
        tmp_path,
        include_working_tree=False,
        diff_manifest=_manifest_entries(20),
        untracked_files=[f"app/untracked_{i:02d}.py" for i in range(10)],
    )
    assert _LARGE_DIFF_HEADING not in build_review_prompt(dirty_24, allow_shell_inspection=True)
    assert _LARGE_DIFF_HEADING not in build_review_prompt(
        committed_with_untracked, allow_shell_inspection=True
    )
    prompt_dirty_25 = build_review_prompt(dirty_25, allow_shell_inspection=True)
    assert _LARGE_DIFF_HEADING in prompt_dirty_25
    assert "25 files, 240 changed lines" in prompt_dirty_25
    assert "dirty untracked paths" in prompt_dirty_25
    assert "git -c core.hooksPath=/dev/null status --short" in prompt_dirty_25
    assert f"dirty working tree against `{'a' * 40}`" in prompt_dirty_25

    # 4. Deduplication across diff_manifest, changed_files, and untracked_files.
    overlap_manifest = _manifest_entries(15, prefix="app/shared")
    overlap_changed = [f"app/shared_{i:03d}.py" for i in range(15)] + [
        f"app/only_changed_{i:02d}.py" for i in range(5)
    ]
    overlap_untracked_24 = [f"app/shared_{i:03d}.py" for i in range(4)] + [
        f"app/only_untracked_{i:02d}.py" for i in range(4)
    ]
    dedup_24 = _review_request(
        tmp_path,
        include_working_tree=True,
        diff_manifest=overlap_manifest,
        changed_files=overlap_changed,
        untracked_files=overlap_untracked_24,
    )
    dedup_25 = _review_request(
        tmp_path,
        include_working_tree=True,
        diff_manifest=overlap_manifest,
        changed_files=overlap_changed,
        untracked_files=[*overlap_untracked_24, "app/only_untracked_04.py"],
    )
    assert _LARGE_DIFF_HEADING not in build_review_prompt(dedup_24, allow_shell_inspection=True)
    assert _LARGE_DIFF_HEADING in build_review_prompt(dedup_25, allow_shell_inspection=True)


def test_large_diff_subagent_protocol_line_boundaries_and_binary_entries(tmp_path: Path) -> None:
    binary_entry = DiffManifestEntry(
        path="app/assets/logo.png",
        change_kind="M",
        is_binary=True,
        added_lines=None,
        deleted_lines=None,
    )
    req_4999 = _review_request(
        tmp_path,
        diff_manifest=[
            binary_entry,
            DiffManifestEntry(
                path="app/core.py",
                change_kind="M",
                added_lines=3000,
                deleted_lines=1999,
            ),
        ],
    )
    req_5000 = _review_request(
        tmp_path,
        diff_manifest=[
            binary_entry,
            DiffManifestEntry(
                path="app/core.py",
                change_kind="M",
                added_lines=3000,
                deleted_lines=2000,
            ),
        ],
    )
    assert _LARGE_DIFF_HEADING not in build_review_prompt(req_4999, allow_shell_inspection=True)
    prompt_5000 = build_review_prompt(req_5000, allow_shell_inspection=True)
    assert _LARGE_DIFF_HEADING in prompt_5000
    assert "2 files, 5000 changed lines" in prompt_5000


def test_large_diff_subagent_protocol_scoped_followup_delta_scope(tmp_path: Path) -> None:
    prev_sha = "c" * 40
    # Small delta over a huge baseline diff_manifest must NOT trigger.
    small_delta = _review_request(
        tmp_path,
        round_num=1,
        prev_head_sha=prev_sha,
        scoped_followup=True,
        include_working_tree=True,
        diff_manifest=_manifest_entries(100, added_lines=100, deleted_lines=50),
        changed_files=[f"app/base_{i:03d}.py" for i in range(100)],
        untracked_files=[f"app/untracked_{i:03d}.py" for i in range(30)],
        delta_diff_manifest=_manifest_entries(
            2, prefix="app/delta", added_lines=20, deleted_lines=5
        ),
        delta_changed_files=["app/delta_000.py", "app/delta_001.py"],
    )
    assert _LARGE_DIFF_HEADING not in build_review_prompt(small_delta, allow_shell_inspection=True)

    # Large delta_diff_manifest triggers and cites prev_head_sha..head_sha.
    large_delta_manifest = _review_request(
        tmp_path,
        round_num=1,
        prev_head_sha=prev_sha,
        scoped_followup=True,
        diff_manifest=_manifest_entries(2, prefix="app/base"),
        delta_diff_manifest=_manifest_entries(
            25, prefix="app/delta", added_lines=10, deleted_lines=0
        ),
    )
    prompt_delta_manifest = build_review_prompt(large_delta_manifest, allow_shell_inspection=True)
    assert _LARGE_DIFF_HEADING in prompt_delta_manifest
    assert "25 files, 250 changed lines" in prompt_delta_manifest
    assert f"`{prev_sha}..{'b' * 40}`" in prompt_delta_manifest
    assert "dirty untracked paths" not in prompt_delta_manifest

    # Large delta_changed_files fallback also triggers.
    large_delta_files = _review_request(
        tmp_path,
        round_num=1,
        prev_head_sha=prev_sha,
        scoped_followup=True,
        delta_changed_files=[f"app/delta_fb_{i:02d}.py" for i in range(25)],
    )
    prompt_delta_files = build_review_prompt(large_delta_files, allow_shell_inspection=True)
    assert _LARGE_DIFF_HEADING in prompt_delta_files
    assert "(25 files)" in prompt_delta_files


def test_large_diff_subagent_protocol_invariants_placement_and_budget(tmp_path: Path) -> None:
    req = _review_request(
        tmp_path,
        diff_manifest=_manifest_entries(177, added_lines=600, deleted_lines=297),
    )
    prompt = build_review_prompt(req, allow_shell_inspection=True)

    # Concise prompt stays well under the 16 KiB budget even for 177 files / 158k+ lines.
    assert len(prompt.encode("utf-8")) < 16 * 1024

    # Emitted right before the fail-closed incomplete_reason bullet and Changed Files Summary.
    heading_idx = prompt.index(_LARGE_DIFF_HEADING)
    incomplete_bullet_idx = prompt.index(
        "- If any required file or diff range cannot be inspected completely, set "
        '`"incomplete_reason"`'
    )
    manifest_idx = prompt.index("## Changed Files Summary")
    assert heading_idx < incomplete_bullet_idx < manifest_idx

    section = prompt[heading_idx:manifest_idx]
    assert "177 files, 158769 changed lines" in section
    assert "spawn_agent" in section and "wait_agent" in section
    assert "200-entry manifest display cap" in section
    assert "disjoint" in section and "directory/subsystem" in section
    assert "Strictly Read-Only" in section
    assert "NEVER create, modify, delete, stage, or commit" in section
    assert "0-Lessons Isolation" in section
    assert "specs/lessons/*" in section
    assert ".forgecruise/state/*" in section
    assert f"`{'a' * 40}..{'b' * 40}`" in section
    assert f"`{'b' * 40}:<path>`" in section
    assert "Lead-Reviewer Verification" in section
    assert "`blocker` / `major`" in section
    assert "`file:line`" in section
    assert 'Calibrated `"incomplete_reason"`' in section
    assert "after partitioned/subagent inspection" in section
