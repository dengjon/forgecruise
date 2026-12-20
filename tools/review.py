"""Read-only pull request review. Report paths, never the content of detected secrets."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
from pathlib import Path

REVIEW = (
    ".github/",
    "docker/",
    "tools/",
    "src/forgecruise/execution/",
    "src/forgecruise/vcs/",
    "src/forgecruise/api/auth.py",
    "src/forgecruise/merging.py",
    "src/forgecruise/storage/",
)
SECRET = re.compile(
    rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|"
    rb"(?:gh[pousr]_|github_pat_|sk-proj-)[a-zA-Z0-9_-]{30,}"
)
PRIVATE = re.compile(
    r"(^|/)(?:\.env(?!\.example$)(?:\..+)?|credentials[^/]*|[^/]+\.(?:pem|key|p12|pfx|token)|id_rsa|id_ed25519)$",
    re.I,
)


def escape(path: str) -> str:
    return (
        path.replace("%", "%25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
        .replace(",", "%2C")
        .replace(":", "%3A")
    )


def review(base: str):
    if not re.fullmatch("[0-9a-f]{40}", base):
        raise ValueError("Expected the pull request base SHA")
    cmd = ["git", "diff", "--no-ext-diff", "--no-textconv", "--no-renames", base, "HEAD"]
    files = subprocess.check_output([*cmd, "--name-only", "-z"]).split(b"\0")[:-1]
    findings = critical = 0
    for name in files:
        path = os.fsdecode(name)
        if path.startswith(REVIEW):
            critical += 1
            print(
                f"::notice file={escape(path)}::Review permissions, isolation and release effects."
            )
        patch = subprocess.check_output([*cmd, "-U0", "--", ":(literal)" + path])
        if (PRIVATE.search(path) and Path(path).exists()) or any(
            SECRET.search(line) for line in patch.splitlines() if line.startswith(b"+")
        ):
            findings += 1
            print(f"::error file={escape(path)}::Potential credential. Remove it before merging.")
    summary = (
        f"Reviewed {len(files)} paths. {critical} sensitive areas, {findings} credential alerts."
    )
    print(summary)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf8") as report:
            report.write("### Pull request review\n" + summary + "\n")
    return findings


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    raise SystemExit(bool(review(parser.parse_args().base)))
