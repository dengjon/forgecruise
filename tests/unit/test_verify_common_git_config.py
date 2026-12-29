"""FIX-040: Narrow canonical digest for linked-worktree `git-common-dir/config`."""

from __future__ import annotations

import os
import shlex
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from forgecruise.workspace import (
    _COMMON_CONFIG_CANON_PREFIX,
    _COMMON_CONFIG_RAW_PREFIX,
    _GIT_METADATA_MAX_FILE_BYTES,
    GitWorktreeSandbox,
    WorkspaceError,
    _digest_linked_common_git_config_bytes,
    _hash_linked_common_git_config_nofollow,
    extract_transient_verify_failure,
)

BASE_CONFIG = (
    "[core]\n"
    "\trepositoryformatversion = 0\n"
    "\tfilemode = true\n"
    "\tbare = false\n"
    "\tlogallrefupdates = true\n"
    '[remote "origin"]\n'
    "\turl = https://github.com/example/repo.git\n"
    "\tfetch = +refs/heads/*:refs/remotes/origin/*\n"
    '[branch "main"]\n'
    "\tremote = origin\n"
    "\tmerge = refs/heads/main\n"
    '[branch "test/basic_func_v0.0.2"]\n'
    "\tremote = origin\n"
    "\tmerge = refs/heads/test/basic_func_v0.0.2\n"
    "[push]\n"
    "\tautoSetupRemote = true\n"
)


def _py_cmd(code: str) -> str:
    return f"python3 -c {shlex.quote(code)}"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_canonical_digest_strips_only_benign_two_line_branch_base_stanzas() -> None:
    """Exempted two-line slash-prefixed branch base stanzas yield identical CANON digests."""
    base_digest = _digest_linked_common_git_config_bytes(BASE_CONFIG.encode("utf-8"))
    assert base_digest.startswith(_COMMON_CONFIG_CANON_PREFIX)

    with_benign = (
        BASE_CONFIG
        + '[branch "fc/FEAT-076-readonly-verify-diff-manifest"]\n'
        + "\tbase = refs/remotes/origin/test/basic_func_v0.0.2\n"
        + '[branch "owner/FIX-040"]\n'
        + "\tbase = refs/heads/main\n"
        + '[branch "team.ops/sub/SPEC-123_v2"]\n'
        + "  base = refs/remotes/origin/release/1.2.3\n"
    )
    assert _digest_linked_common_git_config_bytes(with_benign.encode("utf-8")) == base_digest

    # Benign stanza inserted between existing sections and then removed matches verbatim.
    interleaved = BASE_CONFIG.replace(
        "[push]\n",
        (
            '[branch "fc/FIX-039-publish"]\n'
            "\tbase = refs/remotes/origin/test/basic_func_v0.0.2\n"
            "[push]\n"
        ),
    )
    assert _digest_linked_common_git_config_bytes(interleaved.encode("utf-8")) == base_digest

    # Benign stanza at EOF without trailing newline or with CRLF is also cleanly stripped.
    no_eof_nl = BASE_CONFIG + '[branch "fc/FEAT-077"]\n\tbase = refs/heads/main'
    assert _digest_linked_common_git_config_bytes(no_eof_nl.encode("utf-8")) == base_digest

    crlf_base = BASE_CONFIG.replace("\n", "\r\n")
    crlf_with_benign = crlf_base + '[branch "fc/FEAT-078"]\r\n\tbase = refs/remotes/origin/main\r\n'
    assert _digest_linked_common_git_config_bytes(
        crlf_with_benign.encode("utf-8")
    ) == _digest_linked_common_git_config_bytes(crlf_base.encode("utf-8"))
    assert _digest_linked_common_git_config_bytes(crlf_base.encode("utf-8")) != base_digest


def test_canonical_digest_preserves_remaining_bytes_and_section_order_verbatim() -> None:
    """Any byte, whitespace, comment, or section-order change outside exempted stanzas fails."""
    base_digest = _digest_linked_common_git_config_bytes(BASE_CONFIG.encode("utf-8"))

    # Reordering existing sections must change digest.
    reordered = "[push]\n\tautoSetupRemote = true\n" + BASE_CONFIG.replace(
        "[push]\n\tautoSetupRemote = true\n", ""
    )
    reordered_digest = _digest_linked_common_git_config_bytes(reordered.encode("utf-8"))
    assert reordered_digest.startswith(_COMMON_CONFIG_CANON_PREFIX)
    assert reordered_digest != base_digest

    # Extra blank line or comment outside branch base stanza must change digest.
    with_blank = BASE_CONFIG + "\n"
    with_comment = BASE_CONFIG + "# extra comment\n"
    assert _digest_linked_common_git_config_bytes(with_blank.encode("utf-8")) != base_digest
    assert _digest_linked_common_git_config_bytes(with_comment.encode("utf-8")) != base_digest

    # Standard non-base branch stanza added or modified must change digest.
    with_other_branch = (
        BASE_CONFIG + '[branch "fc/other"]\n\tremote = origin\n\tmerge = refs/heads/fc/other\n'
    )
    other_branch_digest = _digest_linked_common_git_config_bytes(with_other_branch.encode("utf-8"))
    assert other_branch_digest.startswith(_COMMON_CONFIG_CANON_PREFIX)
    assert other_branch_digest != base_digest


@pytest.mark.parametrize(
    "ambiguous_payload",
    [
        # Non-UTF-8 and NUL / bare CR / Unicode line separator
        BASE_CONFIG.encode("utf-8") + b"\xff\xfe\n",
        BASE_CONFIG.encode("utf-8") + b"[core]\n\tx = a\x00b\n",
        (BASE_CONFIG + "[core]\n\tx = a\rb\n").encode("utf-8"),
        (BASE_CONFIG + "[core]\n\tx = a\u2028b\n").encode("utf-8"),
        # Malformed headers
        (BASE_CONFIG + '[branch "fc/x"\n\tbase = refs/heads/main\n').encode("utf-8"),
        (BASE_CONFIG + "[core] fsmonitor = evil\n").encode("utf-8"),
        (BASE_CONFIG + '[branch "fc/x"] # inline comment\n\tbase = refs/heads/main\n').encode(
            "utf-8"
        ),
        (BASE_CONFIG + '[branch "fc/x\\"y"]\n\tbase = refs/heads/main\n').encode("utf-8"),
        (BASE_CONFIG + "[branch.fc/x]\n\tbase = refs/heads/main\n").encode("utf-8"),
        # Backslash continuations and unclosed quotes
        (BASE_CONFIG + "[core]\n\tfsmonitor = evil \\\n").encode("utf-8"),
        (BASE_CONFIG + '[branch "fc/x"]\n\tbase = refs/heads/main\\\n').encode("utf-8"),
        (BASE_CONFIG + '[core]\n\tfsmonitor = "unclosed\n').encode("utf-8"),
        # Unexpected / multi-key / malformed [branch "..."] base stanzas
        (
            BASE_CONFIG + '[branch "fc/x"]\n\tbase = refs/heads/main\n\tmerge = refs/heads/main\n'
        ).encode("utf-8"),
        (BASE_CONFIG + '[branch "fc/x"]\n\tbase = refs/heads/main\n\tremote = origin\n').encode(
            "utf-8"
        ),
        (BASE_CONFIG + '[branch "fc/x"]\n\tbase = refs/heads/main\n\textra = 1\n').encode("utf-8"),
        (BASE_CONFIG + '[branch "fc/x"]\n\tbase = refs/heads/main\n\n[push]\n').encode("utf-8"),
        (BASE_CONFIG + '[branch "fc/x"]\n\tbase = refs/heads/main\n\t# smuggled comment\n').encode(
            "utf-8"
        ),
        (
            BASE_CONFIG + '[branch "fc/x"]\n\t# comment before base\n\tbase = refs/heads/main\n'
        ).encode("utf-8"),
        (BASE_CONFIG + '[branch "fc/x"]\n\tbase = refs/remotes/evil/main\n').encode("utf-8"),
        (BASE_CONFIG + '[branch "fc/x"]\n\tbase = refs/tags/v1\n').encode("utf-8"),
        (BASE_CONFIG + '[branch "fc/x"]\n\tbase = refs/heads/a..b\n').encode("utf-8"),
        (BASE_CONFIG + '[branch "fc/x"]\n\tbase = refs/heads/main # comment\n').encode("utf-8"),
        (BASE_CONFIG + '[branch "fc/x"]\n\tbase = "refs/heads/main"\n').encode("utf-8"),
        (BASE_CONFIG + '[branch "fc/x"]\n\tBASE = refs/heads/main\n').encode("utf-8"),
        (BASE_CONFIG + '[branch "main"]\n\tbase = refs/heads/main\n').encode("utf-8"),
        (BASE_CONFIG + '[branch "fc/../escape"]\n\tbase = refs/heads/main\n').encode("utf-8"),
        (BASE_CONFIG + ' [branch "fc/x"]\n\tbase = refs/heads/main\n').encode("utf-8"),
        (BASE_CONFIG + '[Branch "fc/x"]\n\tbase = refs/heads/main\n').encode("utf-8"),
        (BASE_CONFIG + '[branch "fc/empty"]\n').encode("utf-8"),
    ],
)
def test_canonical_digest_falls_back_to_distinct_raw_prefix_on_ambiguous_syntax(
    ambiguous_payload: bytes,
) -> None:
    """Ambiguous syntax and malformed branch base stanzas fall back to COMMON_CONFIG_RAW:."""
    base_digest = _digest_linked_common_git_config_bytes(BASE_CONFIG.encode("utf-8"))
    ambiguous_digest = _digest_linked_common_git_config_bytes(ambiguous_payload)
    assert base_digest.startswith(_COMMON_CONFIG_CANON_PREFIX)
    assert ambiguous_digest.startswith(_COMMON_CONFIG_RAW_PREFIX)
    assert ambiguous_digest != base_digest


def test_canonical_and_raw_digest_prefixes_never_collide() -> None:
    """A CANON digest can never collide with a RAW fallback digest even on identical payload."""
    canon_input = b"[core]\n\tbare = false\n"
    raw_input = b"[core]\n\tbare = false\n[broken\n"
    canon_digest = _digest_linked_common_git_config_bytes(canon_input)
    raw_digest = _digest_linked_common_git_config_bytes(raw_input)
    assert canon_digest.startswith(_COMMON_CONFIG_CANON_PREFIX)
    assert raw_digest.startswith(_COMMON_CONFIG_RAW_PREFIX)
    assert canon_digest != raw_digest


def test_hash_linked_common_git_config_nofollow_fails_closed_on_invalid_entries(
    tmp_path: Path,
) -> None:
    """Symlinks, non-regular files (dir/FIFO), unreadable, and oversized inputs fail closed."""
    # 1. Symlink (regular target and dangling)
    real_cfg = tmp_path / "real-config"
    real_cfg.write_text(BASE_CONFIG, encoding="utf-8")
    link_cfg = tmp_path / "link-config"
    link_cfg.symlink_to(real_cfg)
    symlinks: list[str] = []
    errors: list[str] = []
    digest = _hash_linked_common_git_config_nofollow(
        link_cfg, rel_label="config", symlink_violations=symlinks, entry_errors=errors
    )
    assert digest == b"SYMLINK"
    assert symlinks == ["config"]
    assert errors == []

    dangling_cfg = tmp_path / "dangling-config"
    dangling_cfg.symlink_to(tmp_path / "does-not-exist")
    symlinks.clear()
    errors.clear()
    digest = _hash_linked_common_git_config_nofollow(
        dangling_cfg, rel_label="config", symlink_violations=symlinks, entry_errors=errors
    )
    assert digest == b"SYMLINK"
    assert symlinks == ["config"]

    # 2. Directory (non-regular)
    dir_cfg = tmp_path / "dir-config"
    dir_cfg.mkdir()
    symlinks.clear()
    errors.clear()
    digest = _hash_linked_common_git_config_nofollow(
        dir_cfg, rel_label="config", symlink_violations=symlinks, entry_errors=errors
    )
    assert digest == b"ERR"
    assert errors and "not a regular file" in errors[0]

    # 3. FIFO (non-regular, must not block due to O_NONBLOCK)
    fifo_cfg = tmp_path / "fifo-config"
    os.mkfifo(fifo_cfg)
    symlinks.clear()
    errors.clear()
    digest = _hash_linked_common_git_config_nofollow(
        fifo_cfg, rel_label="config", symlink_violations=symlinks, entry_errors=errors
    )
    assert digest == b"ERR"
    assert errors and "not a regular file" in errors[0]

    # 4. Oversized file (> max_file_bytes)
    big_cfg = tmp_path / "big-config"
    big_cfg.write_bytes(b"[core]\n\tbare = false\n" + b"a" * 2048)
    symlinks.clear()
    errors.clear()
    digest = _hash_linked_common_git_config_nofollow(
        big_cfg,
        rel_label="config",
        symlink_violations=symlinks,
        entry_errors=errors,
        max_file_bytes=1024,
    )
    assert digest == b"ERR"
    assert errors and "exceeds maximum allowed size" in errors[0]

    # 5. Unreadable file (skip permission assertion if running as root)
    if os.geteuid() != 0:
        unreadable_cfg = tmp_path / "unreadable-config"
        unreadable_cfg.write_text(BASE_CONFIG, encoding="utf-8")
        unreadable_cfg.chmod(0o000)
        try:
            symlinks.clear()
            errors.clear()
            digest = _hash_linked_common_git_config_nofollow(
                unreadable_cfg,
                rel_label="config",
                symlink_violations=symlinks,
                entry_errors=errors,
            )
            assert digest == b"ERR"
            assert errors
        finally:
            unreadable_cfg.chmod(stat.S_IRUSR | stat.S_IWUSR)


def test_capture_snapshot_fails_closed_when_common_config_is_oversized_or_non_regular(
    temp_repo: Path,
    tmp_path: Path,
) -> None:
    """Pre-existing oversized or non-regular common_dir/config fails snapshot capture closed."""
    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=tmp_path / "verify-scratch",
    )
    wt, _ = sb.prepare_worktree("FIX-040", "fc/FIX-040-pre-fail", "main")
    common_dir = Path(_git(temp_repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    common_config = common_dir / "config"
    original_bytes = common_config.read_bytes()
    try:
        # Oversized before verify starts -> WorkspaceError (never silently hashes ERR == ERR)
        common_config.write_bytes(
            original_bytes + b"# " + b"x" * (_GIT_METADATA_MAX_FILE_BYTES + 128) + b"\n"
        )
        with pytest.raises(WorkspaceError, match="exceeds maximum allowed size"):
            sb._capture_checkout_git_snapshot(wt)

        # Non-regular (directory) before verify starts -> WorkspaceError
        common_config.unlink()
        common_config.mkdir()
        with pytest.raises(WorkspaceError, match="not a regular file"):
            sb._capture_checkout_git_snapshot(wt)
    finally:
        if common_config.is_dir():
            common_config.rmdir()
        common_config.write_bytes(original_bytes)
        sb.cleanup_worktree(wt)


def test_linked_worktree_verify_allows_concurrent_sibling_branch_base_add_and_remove(
    temp_repo: Path,
    tmp_path: Path,
) -> None:
    """Synchronized sibling add/remove of benign branch base stanzas passes `_verify_checkout`."""
    # Add realistic standard tracking branch stanza to common_dir/config first.
    _git(temp_repo, "config", "branch.main.remote", "origin")
    _git(temp_repo, "config", "branch.main.merge", "refs/heads/main")
    _git(temp_repo, "config", "branch.fc/FEAT-075-existing.base", "refs/heads/main")

    scratch_root = tmp_path / "verify-scratch"
    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
    )
    wt, _ = sb.prepare_worktree("FIX-040", "fc/FIX-040-concurrent-ok", "main")
    ready_file = tmp_path / "verify-started"
    done_file = tmp_path / "sibling-done"
    sibling_errors: list[BaseException] = []

    def _sibling_worker() -> None:
        try:
            deadline = time.monotonic() + 15.0
            while not ready_file.exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for verify_cmd to start")
                time.sleep(0.01)
            # Simulate concurrent sibling runs adding and removing benign branch base stanzas.
            _git(
                temp_repo,
                "config",
                "branch.fc/FEAT-076-sibling-run.base",
                "refs/remotes/origin/test/basic_func_v0.0.2",
            )
            _git(temp_repo, "config", "branch.owner/FEAT-076.base", "refs/heads/main")
            _git(temp_repo, "config", "--unset", "branch.fc/FEAT-075-existing.base")
        except BaseException as exc:  # pragma: no cover - surfaced in main thread
            sibling_errors.append(exc)
        finally:
            done_file.write_text("ok\n", encoding="utf-8")

    worker = threading.Thread(target=_sibling_worker, daemon=True)
    worker.start()
    try:
        verify_cmd = (
            f"python3 -c 'import pathlib, time; "
            f'pathlib.Path("{ready_file}").write_text("go"); '
            f'done = pathlib.Path("{done_file}"); '
            f"deadline = time.monotonic() + 15.0; "
            f"assert any(done.exists() or (time.sleep(0.01) or False) for _ in range(1500)) "
            f"and time.monotonic() < deadline'"
        )
        res = sb.run_verify(wt, verify_cmd)
        worker.join(timeout=15.0)
        assert not sibling_errors, sibling_errors
        assert res.succeeded, f"stderr={res.stderr}\nstdout={res.stdout}"
        assert list(scratch_root.iterdir()) == []
    finally:
        worker.join(timeout=5.0)
        sb.cleanup_worktree(wt)


def test_mixed_tamper_with_benign_branch_base_stanza_fails_non_retryable_before_git_retry(
    temp_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Benign branch base stanza + ANY tamper fails non-retryable before retry/post-verify git."""
    _git(temp_repo, "config", "branch.main.remote", "origin")
    _git(temp_repo, "config", "branch.main.merge", "refs/heads/main")

    scratch_root = tmp_path / "verify-scratch"
    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        verify_transient_retries=2,
        verify_retry_backoff_sec=0.0,
    )
    wt, _ = sb.prepare_worktree("FIX-040", "fc/FIX-040-mixed-tamper", "main")
    common_dir = Path(_git(temp_repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    common_config = common_dir / "config"
    original_config = common_config.read_bytes()

    real_run_git = sb._run_git
    git_calls_seen: list[list[str]] = []

    def _spy_run_git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        git_calls_seen.append(list(args))
        return real_run_git(args, **kwargs)

    monkeypatch.setattr(sb, "_run_git", _spy_run_git)

    benign_stanza = (
        '[branch "fc/FEAT-076-benign"]\n\tbase = refs/remotes/origin/test/basic_func_v0.0.2\n'
    )
    fake_transient = (
        "echo 'npm error network ECONNRESET "
        "request to https://registry.npmjs.org/x failed' >&2 && exit 1"
    )
    decoy_config = tmp_path / "decoy-config"
    decoy_config.write_text(BASE_CONFIG + benign_stanza, encoding="utf-8")

    # Each case pairs a benign sibling stanza with one tamper and checks both exit 0 and
    # fake transient exit 1 paths for non-retryable fail-closed enforcement.
    def _append_config_cmd(extra: bytes) -> str:
        payload = benign_stanza.encode("utf-8") + extra
        return _py_cmd(
            f"from pathlib import Path; p = Path({str(common_config)!r}); "
            f"p.write_bytes(p.read_bytes() + {payload!r})"
        )

    cases: list[tuple[str, str, str, bool]] = [
        (
            "core.hooksPath",
            _append_config_cmd(b"[core]\n\thooksPath = /tmp/evil\n"),
            "git-common-dir metadata",
            True,
        ),
        (
            "core.fsmonitor",
            _append_config_cmd(b"[core]\n\tfsmonitor = /tmp/evil\n"),
            "git-common-dir metadata",
            False,
        ),
        (
            "include.path",
            _append_config_cmd(b"[include]\n\tpath = /tmp/evil.gitconfig\n"),
            "git-common-dir metadata",
            True,
        ),
        (
            "includeIf",
            _append_config_cmd(b'[includeIf "gitdir:/tmp/"]\n\tpath = /tmp/evil.gitconfig\n'),
            "git-common-dir metadata",
            False,
        ),
        (
            "remote.*",
            _append_config_cmd(b'[remote "evil"]\n\turl = https://evil.example/repo.git\n'),
            "git-common-dir metadata",
            True,
        ),
        (
            "branch merge = ...",
            _append_config_cmd(b'[branch "fc/other"]\n\tmerge = refs/heads/evil\n'),
            "git-common-dir metadata",
            False,
        ),
        (
            "extra key inside branch stanza",
            _append_config_cmd(b"\tmerge = refs/heads/evil\n"),
            "git-common-dir metadata",
            True,
        ),
        (
            "backslash continuation / ambiguous syntax",
            _append_config_cmd(b"[core]\n\tx = evil\\\n"),
            "git-common-dir metadata",
            True,
        ),
        (
            "common_dir/hooks",
            _py_cmd(
                f"from pathlib import Path; "
                f"p = Path({str(common_config)!r}); "
                f"p.write_bytes(p.read_bytes() + {benign_stanza.encode()!r}); "
                f"h = Path({str(common_dir / 'hooks' / 'post-checkout')!r}); "
                f"h.parent.mkdir(parents=True, exist_ok=True); "
                f'h.write_text("#!/bin/sh\\nexit 0\\n", encoding="utf-8")'
            ),
            "git-common-dir metadata",
            True,
        ),
        (
            "common_dir/info",
            _py_cmd(
                f"from pathlib import Path; "
                f"p = Path({str(common_config)!r}); "
                f"p.write_bytes(p.read_bytes() + {benign_stanza.encode()!r}); "
                f"i = Path({str(common_dir / 'info' / 'exclude')!r}); "
                f"i.parent.mkdir(parents=True, exist_ok=True); "
                f'i.write_text("*.evil\\n", encoding="utf-8")'
            ),
            "git-common-dir metadata",
            False,
        ),
        (
            "common_dir/objects/info/alternates",
            _py_cmd(
                f"from pathlib import Path; "
                f"p = Path({str(common_config)!r}); "
                f"p.write_bytes(p.read_bytes() + {benign_stanza.encode()!r}); "
                f"a = Path({str(common_dir / 'objects' / 'info' / 'alternates')!r}); "
                f"a.parent.mkdir(parents=True, exist_ok=True); "
                f'a.write_text("/tmp/evil-objects\\n", encoding="utf-8")'
            ),
            "git-common-dir metadata",
            True,
        ),
        (
            "symlinked common_dir/config",
            _py_cmd(
                f"from pathlib import Path; "
                f"p = Path({str(common_config)!r}); "
                f"p.unlink(); p.symlink_to(Path({str(decoy_config)!r}))"
            ),
            "symlink",
            True,
        ),
        (
            "oversized common_dir/config",
            _py_cmd(
                f"from pathlib import Path; "
                f"p = Path({str(common_config)!r}); "
                f"p.write_bytes(p.read_bytes() + {benign_stanza.encode()!r} + "
                f'b"# " + b"x" * ({_GIT_METADATA_MAX_FILE_BYTES + 128}) + b"\\n")'
            ),
            "exceeds maximum allowed size",
            True,
        ),
    ]
    if os.geteuid() != 0:
        cases.append(
            (
                "unreadable common_dir/config",
                _py_cmd(
                    f"from pathlib import Path; "
                    f"p = Path({str(common_config)!r}); "
                    f"p.write_bytes(p.read_bytes() + {benign_stanza.encode()!r}); "
                    f"p.chmod(0o000)"
                ),
                "permission denied",
                True,
            )
        )

    try:
        for label, mutate_cmd, expected_phrase, emit_transient in cases:
            # Restore clean common_dir state before each case.
            if common_config.is_symlink():
                common_config.unlink()
            elif common_config.exists():
                common_config.chmod(stat.S_IRUSR | stat.S_IWUSR)
                common_config.unlink()
            common_config.write_bytes(original_config)
            hook_path = common_dir / "hooks" / "post-checkout"
            if hook_path.exists():
                hook_path.unlink()
            alt_path = common_dir / "objects" / "info" / "alternates"
            if alt_path.exists():
                alt_path.unlink()
            info_exclude = common_dir / "info" / "exclude"
            if info_exclude.exists():
                info_exclude.unlink()

            cmd = f"{mutate_cmd} && {fake_transient}" if emit_transient else mutate_cmd
            git_calls_seen.clear()
            res = sb.run_verify(wt, cmd)
            assert not res.succeeded, f"Expected mixed tamper rejection for {label!r}"
            assert "checkout .git integrity" in res.stderr.lower(), (
                f"Expected integrity failure for {label!r}, got stderr={res.stderr!r}"
            )
            assert expected_phrase in res.stderr.lower(), (
                f"Expected {expected_phrase!r} for {label!r}, got stderr={res.stderr!r}"
            )
            assert extract_transient_verify_failure(res) is None, (
                f"Tamper {label!r} must be non-retryable, not transient"
            )
            assert not any("checkout" in call for call in git_calls_seen), (label, git_calls_seen)
            assert not any("clean" in call for call in git_calls_seen), (label, git_calls_seen)
            assert not any("--untracked-files=no" in call for call in git_calls_seen), (
                label,
                git_calls_seen,
            )
            assert list(scratch_root.iterdir()) == []
    finally:
        if common_config.is_symlink():
            common_config.unlink()
        elif common_config.exists():
            common_config.chmod(stat.S_IRUSR | stat.S_IWUSR)
            common_config.unlink()
        common_config.write_bytes(original_config)
        for cleanup_path in (
            common_dir / "hooks" / "post-checkout",
            common_dir / "objects" / "info" / "alternates",
            common_dir / "info" / "exclude",
        ):
            if cleanup_path.exists():
                cleanup_path.unlink()
        sb.cleanup_worktree(wt)


def test_standalone_git_config_and_per_worktree_gitdir_config_remain_raw_byte_hashed(
    temp_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standalone `.git/config` and per-worktree `resolved_gitdir/config` remain raw-hashed."""
    benign_stanza = '[branch "fc/FEAT-076-sibling"]\n\tbase = refs/remotes/origin/main\n'

    # 1. Standalone checkout (`git_type == "dir"`): appending a benign branch base stanza fails!
    standalone = tmp_path / "standalone-repo"
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "clone", str(temp_repo), str(standalone)],
        check=True,
        capture_output=True,
    )
    head_sha = _git(standalone, "rev-parse", "HEAD")
    _git(standalone, "checkout", "--detach", head_sha)
    standalone_sb = GitWorktreeSandbox(
        standalone,
        protected_paths=[],
        verify_scratch_root=tmp_path / "standalone-scratch",
        verify_transient_retries=2,
        verify_retry_backoff_sec=0.0,
    )
    standalone_cfg = standalone / ".git" / "config"
    assert (standalone / ".git").is_dir()

    standalone_cmd = _py_cmd(
        f"from pathlib import Path; p = Path({str(standalone_cfg)!r}); "
        f"p.write_bytes(p.read_bytes() + {benign_stanza.encode()!r})"
    )
    res_standalone = standalone_sb._verify_checkout(
        standalone,
        head_sha,
        standalone_cmd,
        stop_event=None,
        cache_dir=None,
    )
    assert not res_standalone.succeeded
    assert "gitdir metadata" in res_standalone.stderr.lower()

    # 2. Linked worktree per-worktree `resolved_gitdir/config`: appending benign stanza still fails!
    scratch_root = tmp_path / "wt-scratch"
    wt_sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        verify_transient_retries=2,
        verify_retry_backoff_sec=0.0,
    )
    wt, _ = wt_sb.prepare_worktree("FIX-040", "fc/FIX-040-wt-config-raw", "main")
    real_run_git = wt_sb._run_git
    git_calls_seen: list[list[str]] = []

    def _spy_run_git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        git_calls_seen.append(list(args))
        return real_run_git(args, **kwargs)

    monkeypatch.setattr(wt_sb, "_run_git", _spy_run_git)
    try:
        wt_cmd = (
            "gd=$(sed 's/^gitdir: //' .git) && "
            "printf '[branch \"fc/FEAT-076-sibling\"]\\n\\tbase = refs/remotes/origin/main\\n' "
            '>> "$gd/config"'
        )
        res_wt = wt_sb.run_verify(wt, wt_cmd)
        assert not res_wt.succeeded
        assert "gitdir metadata" in res_wt.stderr.lower()
        assert not any("checkout" in call for call in git_calls_seen), git_calls_seen
        assert not any("clean" in call for call in git_calls_seen), git_calls_seen
        assert not any("--untracked-files=no" in call for call in git_calls_seen), git_calls_seen
        assert list(scratch_root.iterdir()) == []
    finally:
        wt_sb.cleanup_worktree(wt)
