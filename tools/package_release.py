"""Freeze a reviewed checkout and its pre-staged offline dependency directory."""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path


def package(source: Path, vendor: Path, output: Path):
    inputs = {
        "src/forgecruise": source / "src/forgecruise",
        "tests": source / "tests",
        "tools": source / "tools",
        "web/dist": source / "web/dist",
        "vendor": vendor,
    }
    for folder in inputs.values():
        if not folder.is_dir() or output.resolve().is_relative_to(folder.resolve()):
            raise ValueError("Missing or overlapping release input")
        for file in folder.rglob("*"):
            if file.is_symlink() or not (file.is_dir() or file.is_file()):
                raise ValueError("Release inputs must be ordinary files and directories")
    output.mkdir(mode=0o700)
    for name, folder in inputs.items():
        shutil.copytree(
            folder,
            output / name,
            ignore=shutil.ignore_patterns(
                "__pycache__", "*.pyc", "*.pth", ".pytest_cache", ".env*", "direct_url.json"
            ),
        )
    shutil.copytree(output / "tools/bin", output / "bin")
    for file in output.rglob("*"):
        file.chmod(0o555 if file.is_dir() or file.parent == output / "bin" else 0o444)
    output.chmod(0o555)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--vendor", type=Path, required=True)
    args = parser.parse_args()
    package(Path(__file__).resolve().parents[1], args.vendor, args.output)
