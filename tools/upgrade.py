"""Frozen N-1 check. Run both suites against N and migrate only the trial copy."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Isolated subprocesses do not inherit site-packages, user plugins, credentials or state paths.
BOOTSTRAP = """
import sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path[:0] = [str(root / "src"), str(root / "vendor")]
import forgecruise
if not Path(forgecruise.__file__).resolve().is_relative_to(root / "src"):
    raise RuntimeError("Candidate import mismatch")
"""

TEST = (
    BOOTSTRAP
    + """
import pytest
sys.path.append(str(root / "tests"))
class Baseline:
    def pytest_sessionfinish(self,session,exitstatus):
        stats=session.config.pluginmanager.get_plugin("terminalreporter").stats
        if stats.get("skipped") or stats.get("xfailed"):
            session.exitstatus=1

result=pytest.main(["--import-mode=importlib", "-p", "no:cacheprovider",
                    "--strict-markers", "-q", *sys.argv[3:]],
                   plugins=[Baseline()] if sys.argv[2]=="locked" else [])
raise SystemExit(result)
"""
)

MIGRATE = (
    BOOTSTRAP
    + """
import sqlite3
from forgecruise.storage.migrations import apply_migrations, MIGRATIONS
db=sqlite3.connect(sys.argv[2])
try:
    for _ in range(2):
        if apply_migrations(db)!=MIGRATIONS[-1][0]:
            raise RuntimeError("Migration did not reach expected version")
finally:
    db.close()
"""
)


def checked(argv, script, deadline):
    # Do not inherit FORGECRUISE_STATE_DIR, even for the immutable baseline.
    with tempfile.TemporaryDirectory() as scratch:
        env = dict(
            HOME=scratch,
            TMPDIR=scratch,
            PATH=os.defpath,
            FORGECRUISE_DOCKER_TEST="1",
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        )
        if os.environ.get("FORGECRUISE_IMAGE"):
            env["FORGECRUISE_IMAGE"] = os.environ["FORGECRUISE_IMAGE"]
        subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", script, *argv],
            env=env,
            cwd=scratch,
            check=True,
            timeout=max(1, deadline - time.monotonic()),
        )


def inventory(path, required=None):
    """Require additive migrations preserving every pre-existing column and row."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if (
            db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("Inconsistent database")
        versions = db.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
        if not versions or versions != [(v,) for v in range(1, len(versions) + 1)]:
            raise ValueError("Non-contiguous migrations")
        result = {}
        tables = db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
        for (name,) in tables:
            if required is not None and name not in required:
                continue
            columns = tuple(
                row[0] for row in db.execute("SELECT name FROM pragma_table_info(?)", (name,))
            )
            if required is not None:
                if not set(required[name][0]).issubset(columns):
                    raise ValueError("Historical columns removed")
                columns = required[name][0]

            def quote(value):
                return '"' + value.replace('"', '""') + '"'

            sql = f"SELECT {','.join(map(quote, columns))} FROM {quote(name)}"
            if name == "schema_migrations" and required is not None:
                sql += " WHERE version <= " + str(required[name][1])
            rows = db.execute(
                sql + " ORDER BY " + ",".join(str(i + 1) for i in range(len(columns)))
            )
            digest = hashlib.sha256()
            count = 0
            for row in rows:
                digest.update(repr(row).encode() + b"\n")
                count += 1
            result[name] = (columns, count, digest.hexdigest())
        return result


def verify(candidate, trial):
    if candidate == ROOT or trial.is_relative_to(candidate) or trial.is_relative_to(ROOT):
        raise ValueError("Expected independent candidate and trial state")
    # A daemon's state directory must never be passed in place of the copied database.
    if {p.name for p in trial.iterdir()} != {"forgecruise.db", "config.json"}:
        raise ValueError("Expected only a trial database and configuration")
    db = trial / "forgecruise.db"
    if db.is_symlink() or db.stat().st_nlink != 1:
        raise ValueError("Expected independent trial database")
    baseline = inventory(db)
    deadline = time.monotonic() + 540
    checked(
        [candidate, "locked", ROOT / "tests/test_l0_simulation.py", ROOT / "tests/test_l1.py"],
        TEST,
        deadline,
    )
    checked([candidate, "candidate", candidate / "tests"], TEST, deadline)
    checked([candidate, db], MIGRATE, deadline)
    if inventory(db, baseline) != baseline:
        raise ValueError("Migration altered historical records")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: verify-upgrade RELEASE TRIAL")
    verify(*(Path(s).resolve(strict=True) for s in sys.argv[1:]))
