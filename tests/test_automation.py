"""PR review and release gates run without service credentials or external writes."""

from pathlib import Path
from runpy import run_path
from subprocess import CalledProcessError, run
from sys import executable

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_review_reports_suspicious_additions_without_echoing_values(tmp_path, monkeypatch, capsys):
    review = run_path(str(ROOT / "tools/review.py"))["review"]
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    fixture = "ghp_" + ("x" * 40)

    def diff(cmd):
        if "--name-only" in cmd:
            return b"docker/test\x00safe.txt\x00"
        if cmd[-1].endswith("safe.txt"):
            return ("-" + fixture).encode()
        return ("+" + fixture).encode()

    monkeypatch.setattr("subprocess.check_output", diff)
    assert review("a" * 40) == 1
    output = capsys.readouterr().out
    assert "::notice file=docker/test" in output
    assert "::error file=docker/test" in output
    assert fixture not in output
    with pytest.raises(ValueError):
        review("--invalid")


def test_release_rejects_unrelated_version_before_build(tmp_path):
    # A frozen upgrade trial contains tests and tools, but no build manifest.
    source = tmp_path / "source"
    (source / "tools").mkdir(parents=True)
    for name in ("build-dist.py", "package_release.py"):
        script = ROOT / "tools" / name
        (source / "tools" / name).write_bytes(script.read_bytes())
    (source / "pyproject.toml").write_text('[project]\nversion="1.0.0"\n')
    with pytest.raises(CalledProcessError) as error:
        run(
            [executable, "tools/build-dist.py", "--tag", "v1.0.1"],
            cwd=source,
            check=True,
            capture_output=True,
            text=True,
        )
    assert "must match" in error.value.stderr
    assert not (source / "dist").exists()
