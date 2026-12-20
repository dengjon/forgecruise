"""Build an installable wheel and a read-only offline release from one web build."""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path

from package_release import package

ROOT = Path(__file__).resolve().parents[1]
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".env*", "*.egg-info", ".pytest_cache")


def pip(*args: str) -> None:
    subprocess.run([sys.executable, "-m", "pip", *args], check=True)


def build(output: Path, tag: str | None) -> None:
    if tag and tag != "v" + VERSION:
        raise SystemExit("Release tag must match v<project.version>")
    if sys.version_info[:2] != (3, 12) or platform.machine() != "x86_64" or sys.platform != "linux":
        raise SystemExit("The frozen release targets Linux x86_64 with CPython 3.12")
    if output.exists() and any(output.iterdir()):
        raise SystemExit("Choose an empty output directory")
    web = ROOT / "web" / "dist"
    if not (web / "index.html").is_file():
        raise SystemExit("Build web/dist first with npm run build")
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        source = stage / "source"
        shutil.copytree(ROOT / "src" / "forgecruise", source / "src" / "forgecruise", ignore=IGNORE)
        shutil.copytree(web, source / "src" / "forgecruise" / "_web")
        for name in ("pyproject.toml", "README.md", "LICENSE"):
            shutil.copyfile(ROOT / name, source / name)
        pip(
            "wheel",
            "--no-deps",
            "--no-index",
            "--no-build-isolation",
            "--wheel-dir",
            tmp,
            str(source),
        )
        (wheel,) = stage.glob("*.whl")
        with zipfile.ZipFile(wheel) as z:
            if "forgecruise/_web/index.html" not in z.namelist() or not any(
                name.startswith("forgecruise/_web/assets/") and name.endswith(".js")
                for name in z.namelist()
            ):
                raise RuntimeError("Web application missing from wheel")
        vendor = stage / "vendor"
        pip(
            "install",
            "--no-compile",
            "--only-binary=:all:",
            "--require-hashes",
            "--target",
            str(vendor),
            "-r",
            str(ROOT / "requirements/release.txt"),
        )
        # The release launcher imports packages directly. pip scripts carry host shebangs.
        if (vendor / "bin").is_dir():
            shutil.rmtree(vendor / "bin")
        release = stage / f"forgecruise-{VERSION}-linux-x86_64-py312"
        package(ROOT, vendor, release)
        try:
            subprocess.run(
                [release / "bin/forgecruise", "sim", "run", "--iterations", "5", "--json"],
                check=True,
                cwd=tmp,
            )
            archive = stage / (release.name + ".tar.gz")

            def portable(info: tarfile.TarInfo):
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mtime = int(os.environ.get("SOURCE_DATE_EPOCH", "0"))
                return info

            with tarfile.open(archive, "w:gz") as tar:
                tar.add(release, arcname=release.name, filter=portable)
            with (output / "SHA256SUMS").open("x", encoding="ascii") as checks:
                for item in (wheel, archive):
                    with item.open("rb") as stream:
                        checks.write(
                            f"{hashlib.file_digest(stream, 'sha256').hexdigest()}  {item.name}\n"
                        )
                    shutil.copyfile(item, output / item.name)
        finally:
            for directory, _, _ in os.walk(release):
                Path(directory).chmod(0o700)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    parser.add_argument("--tag")
    args = parser.parse_args()
    build(args.out.resolve(), args.tag)
