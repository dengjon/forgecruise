"""Run the shipped hook against synthetic release trees, no live deployments."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def releases(tmp_path):
    source = tmp_path / "source"
    app = source / "src/forgecruise"
    (app / "storage").mkdir(parents=True)
    (app / "__init__.py").write_text("version=1\n")
    (app / "cli.py").write_text("def main(): print('release-ready')\n")
    migration = app / "storage/migrations.py"
    migration.write_text("""
MIGRATIONS=[(1,''),(2,'')]
def apply_migrations(db):
    db.execute('CREATE TABLE IF NOT EXISTS new_table(name TEXT)')
    db.execute('INSERT OR IGNORE INTO schema_migrations VALUES (2)')
    db.commit()
    return 2
""")
    tests = source / "tests"
    tests.mkdir()
    for filename in ("test_l0_simulation.py", "test_l1.py"):
        (tests / filename).write_text("""
import forgecruise,os
def test_check():
    assert forgecruise.version == 2
    assert os.environ['FORGECRUISE_DOCKER_TEST']=='1'
    assert 'FORGECRUISE_STATE_DIR' not in os.environ
""")
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    site = Path(pytest.__file__).resolve().parents[1]
    for name in ("pytest", "_pytest", "pluggy", "iniconfig", "pygments", "packaging", "py.py"):
        origin = site / name
        if origin.is_dir():
            shutil.copytree(origin, vendor / name, ignore=shutil.ignore_patterns("__pycache__"))
        elif origin.is_file():
            shutil.copyfile(origin, vendor / name)
    (source / "web/dist").mkdir(parents=True)
    shutil.copytree(ROOT / "tools", source / "tools")
    old = tmp_path / "old"
    candidate = tmp_path / "candidate"

    def freeze(target):
        subprocess.run(
            ["python3", source / "tools/package_release.py", target, "--vendor", vendor], check=True
        )

    trial = tmp_path / "trial"
    trial.mkdir()
    (trial / "config.json").write_text("{}")
    with closing(sqlite3.connect(trial / "forgecruise.db")) as db:
        db.executescript("""CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY);
            INSERT INTO schema_migrations VALUES(1);
            CREATE TABLE existing(name TEXT);
            INSERT INTO existing VALUES ('keep');""")
    try:
        freeze(old)
        (app / "__init__.py").write_text("version=2\n")
        yield source, old, candidate, trial, freeze
    finally:
        for root in (old, candidate):
            if root.exists():
                root.chmod(0o700)
                for directory in root.rglob("*"):
                    if directory.is_dir():
                        directory.chmod(0o700)


@pytest.mark.parametrize("failure", [None, "baseline", "candidate", "migration"])
def test_packaged_upgrade_hook(releases, failure):
    source, old, candidate, trial, freeze = releases
    if failure == "baseline":
        (source / "src/forgecruise/__init__.py").write_text("version=3\n")
    if failure == "candidate":
        (source / "tests/test_new.py").write_text("def test_new(): assert False\n")
    if failure == "migration":
        path = source / "src/forgecruise/storage/migrations.py"
        path.write_text(
            path.read_text().replace(
                "db.commit()", 'db.execute("DELETE FROM existing")\n    db.commit()'
            )
        )
    freeze(candidate)
    assert subprocess.check_output([candidate / "bin/forgecruise"]).strip() == b"release-ready"
    proc = subprocess.run(
        [old / "bin/verify-upgrade", candidate, trial], capture_output=True, text=True, timeout=45
    )
    if failure:
        assert proc.returncode != 0
        if failure == "migration":
            assert "historical records" in proc.stderr
        else:
            assert "failed" in proc.stdout
        return
    assert proc.returncode == 0, proc.stdout + proc.stderr
    with closing(sqlite3.connect(trial / "forgecruise.db")) as db:
        assert db.execute("SELECT max(version) FROM schema_migrations").fetchone() == (2,)
        assert db.execute("SELECT name FROM existing").fetchone() == ("keep",)
