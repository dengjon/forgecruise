"""FIX-040 & FIX-049: Narrow linked-worktree `git-common-dir` `config` and `info/refs` guards."""

from __future__ import annotations

import os
import shlex
import shutil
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
    _hash_linked_common_git_info_nofollow,
    _validate_git_info_refs_bytes,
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


_SHA1_A = "0123456789abcdef0123456789abcdef01234567"
_SHA1_B = "fedcba9876543210fedcba9876543210fedcba98"
_SHA1_C = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
_SHA256_A = "0123456789abcdef" * 4
_SHA256_B = "fedcba9876543210" * 4


@pytest.mark.parametrize(
    "valid_payload",
    [
        b"",
        f"{_SHA1_A}\trefs/heads/main\n".encode("ascii"),
        (
            f"{_SHA1_A}\trefs/heads/main\n"
            f"{_SHA1_B}\trefs/heads/fc/FIX-049_v1.2\n"
            f"{_SHA1_C}\trefs/remotes/origin/main\n"
            f"{_SHA1_A}\trefs/stash\n"
            f"{_SHA1_B}\trefs/heads/@\n"
        ).encode("ascii"),
        (
            f"{_SHA1_A}\trefs/heads/main\n"
            f"{_SHA1_B}\trefs/tags/v1.0.0\n"
            f"{_SHA1_C}\trefs/tags/v1.0.0^{{}}\n"
            f"{_SHA1_A}\trefs/tags/v2.0.0\n"
            f"{_SHA1_B}\trefs/tags/v2.0.0^{{}}\n"
        ).encode("ascii"),
        (
            f"{_SHA256_A}\trefs/heads/main\n"
            f"{_SHA256_B}\trefs/tags/v1.0.0\n"
            f"{_SHA256_A}\trefs/tags/v1.0.0^{{}}\n"
        ).encode("ascii"),
        _SHA1_A.encode("ascii") + b"\trefs/heads/feat-\xc3\xa9\n",
    ],
)
def test_validate_git_info_refs_bytes_accepts_valid_payloads(valid_payload: bytes) -> None:
    """Valid empty, SHA-1, SHA-256, byte-oriented, and peeled-tag `info/refs` payloads pass."""
    assert _validate_git_info_refs_bytes(valid_payload) is None


@pytest.mark.parametrize(
    "invalid_payload",
    [
        # Blank lines / missing trailing newline / CRLF / control & NUL bytes
        b"\n",
        f"{_SHA1_A}\trefs/heads/main".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/main\n\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/main\r\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/m\rain\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/m\x00ain\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/m\x01ain\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/m\x1bain\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/m\x7fain\n".encode("ascii"),
        # Wrong delimiters / extra tabs / spaces
        f"{_SHA1_A} refs/heads/main\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/main\textra\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/my branch\n".encode("ascii"),
        f" {_SHA1_A}\trefs/heads/main\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/main \n".encode("ascii"),
        # Invalid OIDs and mixed OID lengths
        f"{_SHA1_A.upper()}\trefs/heads/main\n".encode("ascii"),
        f"{_SHA1_A[:-1]}\trefs/heads/main\n".encode("ascii"),
        f"{_SHA1_A}0\trefs/heads/main\n".encode("ascii"),
        f"{_SHA256_A[:-1]}\trefs/heads/main\n".encode("ascii"),
        f"{_SHA256_A}0\trefs/heads/main\n".encode("ascii"),
        f"{'g' * 40}\trefs/heads/main\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/main\n{_SHA256_A}\trefs/heads/dev\n".encode("ascii"),
        f"{_SHA256_A}\trefs/heads/main\n{_SHA1_A}\trefs/heads/dev\n".encode("ascii"),
        f"{_SHA1_A}\trefs/tags/v1\n{_SHA256_A}\trefs/tags/v1^{{}}\n".encode("ascii"),
        # Invalid refnames
        f"{_SHA1_A}\t\n".encode("ascii"),
        f"{_SHA1_A}\tHEAD\n".encode("ascii"),
        f"{_SHA1_A}\trefs\n".encode("ascii"),
        f"{_SHA1_A}\trefs/\n".encode("ascii"),
        f"{_SHA1_A}\t/refs/heads/main\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/main/\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads//main\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/a..b\n".encode("ascii"),
        f"{_SHA1_A}\trefs/../HEAD\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/a@{{0}}\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/a~1\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/a^1\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/a:b\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/a?b\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/a*b\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/a[0]\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/a\\b\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/main.lock\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/foo.lock/bar\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/.lock\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/.hidden\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/main.\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/foo./bar\n".encode("ascii"),
        f"{_SHA1_A}\trefs/heads/./main\n".encode("ascii"),
        # Orphan, mismatched, duplicate, nested, and malformed peeled-tag records
        f"{_SHA1_A}\trefs/tags/v1^{{}}\n".encode("ascii"),
        f"{_SHA1_A}\trefs/tags/v1\n{_SHA1_B}\trefs/tags/v2^{{}}\n".encode("ascii"),
        (
            f"{_SHA1_A}\trefs/tags/v1\n{_SHA1_B}\trefs/tags/v1^{{}}\n{_SHA1_C}\trefs/tags/v1^{{}}\n"
        ).encode("ascii"),
        f"{_SHA1_A}\trefs/tags/v1\n{_SHA1_B}\trefs/tags/v1^{{}}^{{}}\n".encode("ascii"),
        (
            f"{_SHA1_A}\trefs/tags/v1\n{_SHA1_B}\trefs/heads/main\n{_SHA1_C}\trefs/tags/v1^{{}}\n"
        ).encode("ascii"),
        f"{_SHA1_A}\trefs/tags/v1\n{_SHA1_B}\trefs/tags/v1^{{commit}}\n".encode("ascii"),
    ],
)
def test_validate_git_info_refs_bytes_rejects_malformed_payloads(invalid_payload: bytes) -> None:
    """Malformed `info/refs` payloads fail closed with an explicit error description."""
    err = _validate_git_info_refs_bytes(invalid_payload)
    assert err is not None
    assert "invalid info/refs format" in err


def test_hash_linked_common_git_info_nofollow_omits_valid_refs_and_fails_closed_on_invalid(
    tmp_path: Path,
) -> None:
    """Valid `info/refs` matches absent digest; invalid entries and sibling edits fail closed."""
    info_dir = tmp_path / "info"
    info_dir.mkdir()
    (info_dir / "exclude").write_text("*.pyc\n", encoding="utf-8")

    symlinks: list[str] = []
    errors: list[str] = []
    absent_digest = _hash_linked_common_git_info_nofollow(
        info_dir, rel_label="info", symlink_violations=symlinks, entry_errors=errors
    )
    assert symlinks == []
    assert errors == []

    # Valid empty, SHA-1, peeled-tag, and SHA-256 `info/refs` all match absent digest.
    refs_path = info_dir / "refs"
    for payload in (
        b"",
        f"{_SHA1_A}\trefs/heads/main\n".encode("ascii"),
        f"{_SHA1_A}\trefs/tags/v1\n{_SHA1_B}\trefs/tags/v1^{{}}\n".encode("ascii"),
        f"{_SHA256_A}\trefs/heads/main\n".encode("ascii"),
    ):
        refs_path.write_bytes(payload)
        symlinks.clear()
        errors.clear()
        digest = _hash_linked_common_git_info_nofollow(
            info_dir, rel_label="info", symlink_violations=symlinks, entry_errors=errors
        )
        assert digest == absent_digest
        assert symlinks == []
        assert errors == []

    # Unknown sibling temp file (`refs_XXXXXX`) and nested `sub/refs` change the digest.
    tmp_refs = info_dir / "refs_Ab12Cd"
    tmp_refs.write_bytes(f"{_SHA1_A}\trefs/heads/main\n".encode("ascii"))
    symlinks.clear()
    errors.clear()
    temp_digest = _hash_linked_common_git_info_nofollow(
        info_dir, rel_label="info", symlink_violations=symlinks, entry_errors=errors
    )
    assert temp_digest != absent_digest
    assert symlinks == []
    assert errors == []
    tmp_refs.unlink()

    nested_dir = info_dir / "sub"
    nested_dir.mkdir()
    (nested_dir / "refs").write_bytes(f"{_SHA1_A}\trefs/heads/main\n".encode("ascii"))
    symlinks.clear()
    errors.clear()
    nested_digest = _hash_linked_common_git_info_nofollow(
        info_dir, rel_label="info", symlink_violations=symlinks, entry_errors=errors
    )
    assert nested_digest != absent_digest
    shutil.rmtree(nested_dir)

    # 1. Symlink (regular target and dangling) -> symlink_violations["info/refs"]
    target_refs = tmp_path / "real-refs"
    target_refs.write_bytes(f"{_SHA1_A}\trefs/heads/main\n".encode("ascii"))
    refs_path.unlink()
    refs_path.symlink_to(target_refs)
    symlinks.clear()
    errors.clear()
    sym_digest = _hash_linked_common_git_info_nofollow(
        info_dir, rel_label="info", symlink_violations=symlinks, entry_errors=errors
    )
    assert sym_digest != absent_digest
    assert symlinks == ["info/refs"]
    assert errors == []

    refs_path.unlink()
    refs_path.symlink_to(tmp_path / "missing-refs")
    symlinks.clear()
    errors.clear()
    dangling_digest = _hash_linked_common_git_info_nofollow(
        info_dir, rel_label="info", symlink_violations=symlinks, entry_errors=errors
    )
    assert dangling_digest != absent_digest
    assert symlinks == ["info/refs"]
    assert errors == []

    # 2. Directory (non-regular)
    refs_path.unlink()
    refs_path.mkdir()
    symlinks.clear()
    errors.clear()
    dir_digest = _hash_linked_common_git_info_nofollow(
        info_dir, rel_label="info", symlink_violations=symlinks, entry_errors=errors
    )
    assert dir_digest != absent_digest
    assert symlinks == []
    assert errors and "not a regular file" in errors[0]

    # 3. FIFO (non-regular, must not block)
    refs_path.rmdir()
    os.mkfifo(refs_path)
    symlinks.clear()
    errors.clear()
    fifo_digest = _hash_linked_common_git_info_nofollow(
        info_dir, rel_label="info", symlink_violations=symlinks, entry_errors=errors
    )
    assert fifo_digest != absent_digest
    assert symlinks == []
    assert errors and "not a regular file" in errors[0]

    # 4. Oversized file (> max_file_bytes)
    refs_path.unlink()
    line = f"{_SHA1_A}\trefs/heads/main\n".encode("ascii")
    refs_path.write_bytes(line * 40)
    symlinks.clear()
    errors.clear()
    big_digest = _hash_linked_common_git_info_nofollow(
        info_dir,
        rel_label="info",
        symlink_violations=symlinks,
        entry_errors=errors,
        max_file_bytes=512,
    )
    assert big_digest != absent_digest
    assert symlinks == []
    assert errors and "exceeds maximum allowed size" in errors[0]

    # 5. Malformed payload
    refs_path.write_bytes(b"not-a-valid-info-refs-line\n")
    symlinks.clear()
    errors.clear()
    bad_digest = _hash_linked_common_git_info_nofollow(
        info_dir, rel_label="info", symlink_violations=symlinks, entry_errors=errors
    )
    assert bad_digest != absent_digest
    assert symlinks == []
    assert errors and "invalid info/refs format" in errors[0]

    # 6. Unreadable file (skip permission assertion when running as root)
    if os.geteuid() != 0:
        refs_path.write_bytes(f"{_SHA1_A}\trefs/heads/main\n".encode("ascii"))
        refs_path.chmod(0o000)
        try:
            symlinks.clear()
            errors.clear()
            unreadable_digest = _hash_linked_common_git_info_nofollow(
                info_dir, rel_label="info", symlink_violations=symlinks, entry_errors=errors
            )
            assert unreadable_digest != absent_digest
            assert symlinks == []
            assert errors
        finally:
            refs_path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def test_capture_snapshot_fails_closed_on_invalid_common_info_refs(
    temp_repo: Path,
    tmp_path: Path,
) -> None:
    """Pre-existing invalid `common_dir/info/refs` fails closed at snapshot capture."""
    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=tmp_path / "verify-scratch",
    )
    wt, _ = sb.prepare_worktree("FIX-049", "fc/FIX-049-capture-fail", "main")
    common_dir = Path(_git(temp_repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    info_dir = common_dir / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    refs_path = info_dir / "refs"
    decoy_refs = tmp_path / "decoy-refs"
    decoy_refs.write_bytes(f"{_SHA1_A}\trefs/heads/main\n".encode("ascii"))

    def _clear_refs() -> None:
        if refs_path.is_symlink() or refs_path.is_file() or refs_path.is_fifo():
            if not refs_path.is_symlink():
                refs_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
            refs_path.unlink()
        elif refs_path.is_dir():
            shutil.rmtree(refs_path)

    try:
        # Malformed payloads (missing newline, mixed OIDs, invalid refname, orphan/duplicate ^{},
        # and control/NUL bytes) all fail closed at snapshot capture.
        capture_malformed_cases: list[tuple[bytes, str]] = [
            (f"{_SHA1_A}\trefs/heads/main".encode("ascii"), "missing trailing newline"),
            (
                f"{_SHA1_A}\trefs/heads/main\n{_SHA256_A}\trefs/heads/dev\n".encode("ascii"),
                "mixed OID lengths",
            ),
            (f"{_SHA1_A}\trefs/heads/a..b\n".encode("ascii"), "invalid refname"),
            (f"{_SHA1_A}\trefs/tags/v1^{{}}\n".encode("ascii"), "invalid peeled-tag record"),
            (
                (
                    f"{_SHA1_A}\trefs/tags/v1\n"
                    f"{_SHA1_B}\trefs/tags/v1^{{}}\n"
                    f"{_SHA1_C}\trefs/tags/v1^{{}}\n"
                ).encode("ascii"),
                "invalid peeled-tag record",
            ),
            (f"{_SHA1_A}\trefs/heads/m\x00ain\n".encode("ascii"), "invalid refname"),
        ]
        for bad_payload, expected_msg in capture_malformed_cases:
            _clear_refs()
            refs_path.write_bytes(bad_payload)
            with pytest.raises(WorkspaceError, match=expected_msg):
                sb._capture_checkout_git_snapshot(wt)

        # Oversized valid-looking payload
        _clear_refs()
        line = f"{_SHA1_A}\trefs/heads/main\n".encode("ascii")
        refs_path.write_bytes(line * ((_GIT_METADATA_MAX_FILE_BYTES // len(line)) + 2))
        with pytest.raises(WorkspaceError, match="exceeds maximum allowed size"):
            sb._capture_checkout_git_snapshot(wt)

        # Symlink
        _clear_refs()
        refs_path.symlink_to(decoy_refs)
        with pytest.raises(WorkspaceError, match="symlinked git-common-dir metadata"):
            sb._capture_checkout_git_snapshot(wt)

        # Directory
        _clear_refs()
        refs_path.mkdir()
        with pytest.raises(WorkspaceError, match="not a regular file"):
            sb._capture_checkout_git_snapshot(wt)

        # FIFO
        _clear_refs()
        os.mkfifo(refs_path)
        with pytest.raises(WorkspaceError, match="not a regular file"):
            sb._capture_checkout_git_snapshot(wt)

        # Unreadable
        if os.geteuid() != 0:
            _clear_refs()
            refs_path.write_bytes(f"{_SHA1_A}\trefs/heads/main\n".encode("ascii"))
            refs_path.chmod(0o000)
            with pytest.raises(WorkspaceError, match="Permission denied"):
                sb._capture_checkout_git_snapshot(wt)
    finally:
        _clear_refs()
        sb.cleanup_worktree(wt)


def test_linked_worktree_verify_allows_real_git_update_server_info_lifecycle(
    temp_repo: Path,
    tmp_path: Path,
) -> None:
    """Real `git update-server-info` absent -> valid -> refreshed -> removed passes `run_verify`."""
    # Create an annotated tag so real `git update-server-info` emits peeled `^{}` records.
    _git(temp_repo, "tag", "-a", "v1.0.0", "-m", "annotated tag for info/refs test")
    common_dir = Path(_git(temp_repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    refs_path = common_dir / "info" / "refs"
    if refs_path.exists():
        refs_path.unlink()

    scratch_root = tmp_path / "verify-scratch"
    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
    )
    wt, _ = sb.prepare_worktree("FIX-049", "fc/FIX-049-update-server-info", "main")

    def _run_with_sibling_action(action: Any) -> None:
        ready_file = tmp_path / f"ready-{time.monotonic_ns()}"
        done_file = tmp_path / f"done-{time.monotonic_ns()}"
        sibling_errors: list[BaseException] = []

        def _worker() -> None:
            try:
                deadline = time.monotonic() + 15.0
                while not ready_file.exists():
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for verify_cmd to start")
                    time.sleep(0.01)
                action()
            except BaseException as exc:  # pragma: no cover - surfaced in main thread
                sibling_errors.append(exc)
            finally:
                done_file.write_text("ok\n", encoding="utf-8")

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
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
            thread.join(timeout=15.0)
            assert not sibling_errors, sibling_errors
            assert res.succeeded, f"stderr={res.stderr}\nstdout={res.stdout}"
            assert list(scratch_root.iterdir()) == []
        finally:
            thread.join(timeout=5.0)

    try:
        # 1. Absent -> created by real `git update-server-info` (with peeled tag `^{}`).
        assert not refs_path.exists()
        _run_with_sibling_action(lambda: _git(temp_repo, "update-server-info"))
        assert refs_path.is_file()
        first_bytes = refs_path.read_bytes()
        assert b"\trefs/tags/v1.0.0^{}\n" in first_bytes

        # 2. Existing valid -> refreshed by real `git update-server-info` after new ref added.
        def _add_ref_and_refresh() -> None:
            _git(temp_repo, "tag", "-a", "v2.0.0", "-m", "second annotated tag")
            _git(temp_repo, "update-server-info")

        _run_with_sibling_action(_add_ref_and_refresh)
        second_bytes = refs_path.read_bytes()
        assert second_bytes != first_bytes
        assert b"\trefs/tags/v2.0.0^{}\n" in second_bytes

        # 3. Existing valid -> removed mid-verify.
        _run_with_sibling_action(lambda: refs_path.unlink())
        assert not refs_path.exists()
    finally:
        if refs_path.exists():
            refs_path.unlink()
        sb.cleanup_worktree(wt)


def test_common_info_refs_refresh_paired_with_tamper_or_invalid_refs_fails_closed(
    temp_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Valid `info/refs` refresh + sibling tamper, unknown temp/nested refs, or bad refs fails."""
    scratch_root = tmp_path / "verify-scratch"
    sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        verify_transient_retries=2,
        verify_retry_backoff_sec=0.0,
    )
    wt, _ = sb.prepare_worktree("FIX-049", "fc/FIX-049-info-refs-tamper", "main")
    common_dir = Path(_git(temp_repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    common_config = common_dir / "config"
    original_config = common_config.read_bytes()
    info_dir = common_dir / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    refs_path = info_dir / "refs"
    decoy_refs = tmp_path / "decoy-valid-refs"
    decoy_refs.write_bytes(f"{_SHA1_A}\trefs/heads/main\n".encode("ascii"))

    real_run_git = sb._run_git
    git_calls_seen: list[list[str]] = []

    def _spy_run_git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        git_calls_seen.append(list(args))
        return real_run_git(args, **kwargs)

    monkeypatch.setattr(sb, "_run_git", _spy_run_git)

    refresh_cmd = (
        f"git -C {shlex.quote(str(temp_repo))} -c core.hooksPath=/dev/null update-server-info"
    )
    fake_transient = (
        "echo 'npm error network ECONNRESET "
        "request to https://registry.npmjs.org/x failed' >&2 && exit 1"
    )

    valid_line = f"{_SHA1_A}\trefs/heads/main\n".encode("ascii")
    missing_nl_payload = f"{_SHA1_A}\trefs/heads/main".encode("ascii")
    mixed_oid_payload = f"{_SHA1_A}\trefs/heads/main\n{_SHA256_A}\trefs/heads/dev\n".encode("ascii")
    invalid_ref_payload = f"{_SHA1_A}\trefs/heads/a..b\n".encode("ascii")
    orphan_peel_payload = f"{_SHA1_A}\trefs/tags/v1^{{}}\n".encode("ascii")
    dup_peel_payload = (
        f"{_SHA1_A}\trefs/tags/v1\n{_SHA1_B}\trefs/tags/v1^{{}}\n{_SHA1_C}\trefs/tags/v1^{{}}\n"
    ).encode("ascii")
    nul_byte_payload = f"{_SHA1_A}\trefs/heads/m\x00ain\n".encode("ascii")

    cases: list[tuple[str, str, str, bool]] = [
        # Valid `info/refs` refresh paired with protected sibling tampering
        (
            "info/refs + info/exclude",
            f"{refresh_cmd} && "
            + _py_cmd(
                f"from pathlib import Path; "
                f"Path({str(info_dir / 'exclude')!r}).write_text('*.evil\\n', encoding='utf-8')"
            ),
            "git-common-dir metadata",
            True,
        ),
        (
            "info/refs + info/attributes",
            f"{refresh_cmd} && "
            + _py_cmd(
                f"from pathlib import Path; "
                f"Path({str(info_dir / 'attributes')!r})"
                f".write_text('* filter=evil\\n', encoding='utf-8')"
            ),
            "git-common-dir metadata",
            False,
        ),
        (
            "info/refs + hooks/*",
            f"{refresh_cmd} && "
            + _py_cmd(
                f"from pathlib import Path; "
                f"h = Path({str(common_dir / 'hooks' / 'post-checkout')!r}); "
                f"h.parent.mkdir(parents=True, exist_ok=True); "
                f"h.write_text('#!/bin/sh\\nexit 0\\n', encoding='utf-8')"
            ),
            "git-common-dir metadata",
            True,
        ),
        (
            "info/refs + objects/info/alternates",
            f"{refresh_cmd} && "
            + _py_cmd(
                f"from pathlib import Path; "
                f"a = Path({str(common_dir / 'objects' / 'info' / 'alternates')!r}); "
                f"a.parent.mkdir(parents=True, exist_ok=True); "
                f"a.write_text('/tmp/evil-objects\\n', encoding='utf-8')"
            ),
            "git-common-dir metadata",
            True,
        ),
        (
            "info/refs + disallowed config edit",
            f"{refresh_cmd} && "
            + _py_cmd(
                f"from pathlib import Path; p = Path({str(common_config)!r}); "
                f"p.write_bytes(p.read_bytes() + b'[core]\\n\\thooksPath = /tmp/evil\\n')"
            ),
            "git-common-dir metadata",
            True,
        ),
        # Unknown temp files and nested `info/sub/refs` remain strictly hashed
        (
            "unknown temp info/refs_XXXXXX",
            f"{refresh_cmd} && "
            + _py_cmd(
                f"from pathlib import Path; "
                f"Path({str(info_dir / 'refs_XXXXXX')!r}).write_bytes({valid_line!r})"
            ),
            "git-common-dir metadata",
            True,
        ),
        (
            "nested info/sub/refs",
            f"{refresh_cmd} && "
            + _py_cmd(
                f"from pathlib import Path; "
                f"p = Path({str(info_dir / 'sub' / 'refs')!r}); "
                f"p.parent.mkdir(parents=True, exist_ok=True); "
                f"p.write_bytes({valid_line!r})"
            ),
            "git-common-dir metadata",
            False,
        ),
        # Invalid `common_dir/info/refs` created/corrupted mid-verify
        (
            "malformed info/refs (missing trailing newline)",
            _py_cmd(
                f"from pathlib import Path; "
                f"Path({str(refs_path)!r}).write_bytes({missing_nl_payload!r})"
            ),
            "missing trailing newline",
            True,
        ),
        (
            "malformed info/refs (mixed OID lengths)",
            _py_cmd(
                f"from pathlib import Path; "
                f"Path({str(refs_path)!r}).write_bytes({mixed_oid_payload!r})"
            ),
            "mixed oid lengths",
            False,
        ),
        (
            "malformed info/refs (invalid refname)",
            _py_cmd(
                f"from pathlib import Path; "
                f"Path({str(refs_path)!r}).write_bytes({invalid_ref_payload!r})"
            ),
            "invalid refname",
            False,
        ),
        (
            "malformed info/refs (orphan peeled tag)",
            _py_cmd(
                f"from pathlib import Path; "
                f"Path({str(refs_path)!r}).write_bytes({orphan_peel_payload!r})"
            ),
            "invalid peeled-tag record",
            True,
        ),
        (
            "malformed info/refs (duplicate peeled tag)",
            _py_cmd(
                f"from pathlib import Path; "
                f"Path({str(refs_path)!r}).write_bytes({dup_peel_payload!r})"
            ),
            "invalid peeled-tag record",
            False,
        ),
        (
            "malformed info/refs (NUL/control byte)",
            _py_cmd(
                f"from pathlib import Path; "
                f"Path({str(refs_path)!r}).write_bytes({nul_byte_payload!r})"
            ),
            "invalid refname",
            True,
        ),
        (
            "symlinked info/refs",
            _py_cmd(
                f"from pathlib import Path; p = Path({str(refs_path)!r}); "
                f"p.unlink(missing_ok=True); p.symlink_to(Path({str(decoy_refs)!r}))"
            ),
            "symlink",
            True,
        ),
        (
            "directory info/refs",
            _py_cmd(
                f"from pathlib import Path; p = Path({str(refs_path)!r}); "
                f"p.unlink(missing_ok=True); p.mkdir()"
            ),
            "not a regular file",
            True,
        ),
        (
            "fifo info/refs",
            _py_cmd(
                f"import os; from pathlib import Path; p = Path({str(refs_path)!r}); "
                f"p.unlink(missing_ok=True); os.mkfifo(p)"
            ),
            "not a regular file",
            False,
        ),
        (
            "oversized info/refs",
            _py_cmd(
                f"from pathlib import Path; "
                f"line = {valid_line!r}; "
                f"n = ({_GIT_METADATA_MAX_FILE_BYTES} // len(line)) + 2; "
                f"Path({str(refs_path)!r}).write_bytes(line * n)"
            ),
            "exceeds maximum allowed size",
            True,
        ),
    ]
    if os.geteuid() != 0:
        cases.append(
            (
                "unreadable info/refs",
                _py_cmd(
                    f"from pathlib import Path; p = Path({str(refs_path)!r}); "
                    f"p.write_bytes({valid_line!r}); "
                    f"p.chmod(0o000)"
                ),
                "permission denied",
                True,
            )
        )

    def _reset_common_dir() -> None:
        common_config.write_bytes(original_config)
        if refs_path.is_symlink() or refs_path.is_file() or refs_path.is_fifo():
            if not refs_path.is_symlink():
                refs_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
            refs_path.unlink()
        elif refs_path.is_dir():
            shutil.rmtree(refs_path)
        for p in (
            info_dir / "exclude",
            info_dir / "attributes",
            info_dir / "refs_XXXXXX",
            common_dir / "hooks" / "post-checkout",
            common_dir / "objects" / "info" / "alternates",
        ):
            if p.exists() or p.is_symlink():
                p.unlink()
        sub_dir = info_dir / "sub"
        if sub_dir.exists():
            shutil.rmtree(sub_dir)

    try:
        for label, mutate_cmd, expected_phrase, emit_transient in cases:
            _reset_common_dir()
            cmd = f"{mutate_cmd} && {fake_transient}" if emit_transient else mutate_cmd
            git_calls_seen.clear()
            res = sb.run_verify(wt, cmd)
            assert not res.succeeded, f"Expected rejection for {label!r}"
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
        _reset_common_dir()
        sb.cleanup_worktree(wt)


def test_standalone_and_per_worktree_info_refs_remain_raw_hashed(
    temp_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standalone `.git/info/refs` and per-worktree `info/refs` remain raw-hashed."""
    valid_refs = f"{_SHA1_A}\trefs/heads/main\n".encode("ascii")

    # 1. Standalone checkout (`git_type == "dir"`): creating valid `.git/info/refs` fails closed!
    standalone = tmp_path / "standalone-info-refs"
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
        verify_scratch_root=tmp_path / "standalone-info-scratch",
        verify_transient_retries=2,
        verify_retry_backoff_sec=0.0,
    )
    standalone_info_refs = standalone / ".git" / "info" / "refs"
    if standalone_info_refs.exists():
        standalone_info_refs.unlink()

    res_standalone = standalone_sb._verify_checkout(
        standalone,
        head_sha,
        _py_cmd(
            f"from pathlib import Path; p = Path({str(standalone_info_refs)!r}); "
            f"p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes({valid_refs!r})"
        ),
        stop_event=None,
        cache_dir=None,
    )
    assert not res_standalone.succeeded
    assert "gitdir metadata" in res_standalone.stderr.lower()

    # 2. Linked worktree per-worktree `resolved_gitdir/info/refs`: creating valid `info/refs` fails!
    scratch_root = tmp_path / "wt-info-scratch"
    wt_sb = GitWorktreeSandbox(
        temp_repo,
        protected_paths=[],
        verify_scratch_root=scratch_root,
        verify_transient_retries=2,
        verify_retry_backoff_sec=0.0,
    )
    wt, _ = wt_sb.prepare_worktree("FIX-049", "fc/FIX-049-wt-info-refs-raw", "main")
    real_run_git = wt_sb._run_git
    git_calls_seen: list[list[str]] = []

    def _spy_run_git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        git_calls_seen.append(list(args))
        return real_run_git(args, **kwargs)

    monkeypatch.setattr(wt_sb, "_run_git", _spy_run_git)
    try:
        wt_cmd = (
            "gd=$(sed 's/^gitdir: //' .git) && "
            'mkdir -p "$gd/info" && '
            f'printf "{_SHA1_A}\\trefs/heads/main\\n" > "$gd/info/refs"'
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
