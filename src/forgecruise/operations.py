"""Offline maintenance under the same writer lock as the daemon."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import zipfile
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from forgecruise.canonical import canonical_bytes, sha256_bytes
from forgecruise.errors import GateBlockedError, ValidationError
from forgecruise.health import progress
from forgecruise.models import EvidenceBundle, Project, Run, RunState
from forgecruise.runtime import (
    DATABASE,
    LEGACY_DATABASE,
    database_path,
    exclusive,
    load_local_config,
    resolve_state_dir,
    save_secret,
)
from forgecruise.storage.migrations import MIGRATIONS
from forgecruise.storage.object_store import LocalObjectStore

TERMINAL = {RunState.CLOSED, RunState.MERGED}
CONFIG = {"adapter", "project_id", "repo_path", "default_branch", "provider", "vcs_adapter"}
SENSITIVE = re.compile(
    rb"-----BEGIN [A-Z ]*PRIVATE KEY|(?:gh[pousr]_|github_pat_|glpat-|sk-)[A-Za-z0-9_-]{16,}|"
    rb"Bearer [a-zA-Z0-9_.-]{12,}|https?://[^/\s]+:[^/\s]+@|"
    rb"(?:token|password|secret|api_key)[\\\"' ]*[:=][\\\"' ]*[a-z0-9_.-]{12,}",
    re.I,
)


def require(ok, reason):
    if not ok:
        raise GateBlockedError(reason)


def digest(path):
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def database(state):
    path = database_path(state)
    require(path.is_file() and not path.is_symlink(), "Expected initialized SQLite instance")
    return closing(sqlite3.connect(path))


def project_of(db):
    rows = db.execute("SELECT payload_json FROM projects").fetchall()
    require(len(rows) == 1, "Expected exactly one project")
    return Project.model_validate_json(rows[0][0])


def verify_db(db, drain=True):
    db.execute("PRAGMA trusted_schema=OFF")
    require(
        db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        and not db.execute("PRAGMA foreign_key_check").fetchone(),
        "SQLite integrity failure",
    )
    versions = db.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
    require(versions == [(v,) for v, _ in MIGRATIONS], "Schema version mismatch")
    if drain:
        require(
            not db.execute(
                "SELECT 1 FROM runs WHERE state NOT IN ('Merged','Closed') "
                "UNION SELECT 1 FROM outstanding_usage UNION SELECT 1 FROM publications "
                "UNION SELECT 1 FROM merge_intents WHERE state NOT IN "
                "('Merged','Rejected','Cancelled')"
            ).fetchone(),
            "Drain all runs and intents first",
        )
    for value, expected in db.execute("SELECT payload_json,bundle_digest FROM bundles"):
        bundle = EvidenceBundle.model_validate_json(value)
        if bundle.seal:
            from forgecruise.evidence import verify_signature

            verify_signature(bundle)
        require(
            bundle.compute_digest() == bundle.bundle_digest == expected, "Evidence digest mismatch"
        )
    return project_of(db)


def references(db):
    for run_id, data in db.execute("SELECT run_id,payload_json FROM runs"):
        for feedback in json.loads(data).get("feedback", []):
            if feedback.get("log"):
                yield run_id, feedback["log"]
    for table, column in (
        ("attempts", "patch_digest"),
        ("candidates", "patch_digest"),
        ("bundles", "items"),
        ("publications", "items"),
    ):
        payload = "staged" if table == "publications" else "payload_json"
        for run_id, data in db.execute(f"SELECT run_id,{payload} FROM {table}"):
            value = json.loads(data)[column]
            if column == "items":
                for item in value:
                    yield run_id, item["object_digest"]
            elif value:
                yield run_id, value


def validate_snapshot(state):
    with database(state) as db:
        project = verify_db(db)
        require(not db.execute("SELECT 1 FROM members").fetchone(), "Credential records found")
        require(
            load_local_config(state)["project_id"] == project.project_id, "Configuration mismatch"
        )
        store = LocalObjectStore(state / "objects")
        deleted = {
            d for (d,) in db.execute("SELECT digest FROM gc_objects WHERE deleted_at IS NOT NULL")
        }
        for _, d in references(db):
            require(store.verify(d) or d in deleted, "Missing evidence")
        return project


def collect(state, now):
    """Start the grace clock when the last retained reference disappears."""
    store = LocalObjectStore(state / "objects")
    deleted = []
    with database(state) as db:
        project = verify_db(db, False)
        keep = {r for (r,) in db.execute("SELECT run_id FROM pins")}
        runs = [
            Run.model_validate_json(row[0])
            for row in db.execute("SELECT payload_json FROM runs ORDER BY updated_at DESC,run_id")
        ]
        for i, run in enumerate(runs):
            if (
                run.state not in TERMINAL
                or run.remote_pending
                or i < project.retention_recent_runs
                or now - run.updated_at < timedelta(days=project.retention_days)
            ):
                keep.add(run.run_id)
        live = {d for r, d in references(db) if r in keep}
        with db:
            for d in live:
                require(store.verify(d), "Missing retained evidence")
                db.execute("DELETE FROM gc_objects WHERE digest=?", (d,))
            for d in set(store.list_digests()) - live:
                require(store.verify(d), "Corrupt object")
                row = db.execute(
                    "SELECT orphaned_at,deleted_at FROM gc_objects WHERE digest=?", (d,)
                ).fetchone()
                if not row or row[1]:
                    db.execute(
                        "INSERT OR REPLACE INTO gc_objects VALUES (?,?,NULL)", (d, now.isoformat())
                    )
                elif now - datetime.fromisoformat(row[0]) >= timedelta(
                    days=max(7, project.gc_grace_days)
                ):
                    db.execute(
                        "UPDATE gc_objects SET deleted_at=? WHERE digest=?", (now.isoformat(), d)
                    )
                    deleted.append(d)
        for d in deleted:
            store.delete(d)
    return {"deleted": sorted(deleted), "retained_runs": len(keep)}


def monitor(state, now):
    """Offline operator report. No credential material in output."""
    with database(state) as db:
        project = verify_db(db, False)
        alerts = []
        if (state / "paused").exists():
            alerts.append("paused")
        if not db.execute("SELECT 1 FROM members WHERE role='admin'").fetchone():
            alerts.append("missing_admin")
        for actor, issued in db.execute("SELECT actor_id,issued FROM members ORDER BY actor_id"):
            if now - datetime.fromisoformat(issued) >= timedelta(days=90):
                alerts.append("rotate:" + actor)
        for (payload,) in db.execute("SELECT payload_json FROM runs"):
            run = Run.model_validate_json(payload)
            if progress(run, now)["stalled"]:
                alerts.append("stalled:" + run.run_id)
        for table, condition in (
            ("exceptions", "state='Open'"),
            ("merge_intents", "state='Unknown'"),
            ("publications", "1"),
            ("reservations", "1"),
            ("phase_reservations", "1"),
        ):
            count = db.execute(f"SELECT count(*) FROM {table} WHERE {condition}").fetchone()[0]
            if count:
                alerts.append(f"{table}:{count}")
        return {"project_id": project.project_id, "healthy": not alerts, "alerts": alerts}


def snapshot(state, target, *, portable):
    with database(state) as src, closing(sqlite3.connect(target)) as dst:
        verify_db(src)
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
        if portable:
            dst.execute("DELETE FROM members")
            dst.commit()
            dst.execute("VACUUM")


def scan(data):
    require(not SENSITIVE.search(data), "Possible credential in snapshot, export blocked")
    for key in (
        "FORGECRUISE_VCS_TOKEN",
        "FORGECRUISE_VCS_WEBHOOK_SECRET",
        "FORGECRUISE_TOKEN",
        "FORGECRUISE_OPENAI_API_KEY",
    ):
        for variable in (key, key.replace("FORGECRUISE_", "PLANFERRY_")):
            secret = os.getenv(variable)
            require(not secret or secret.encode() not in data, "Credential in snapshot")


def backup(state, path):
    cfg = load_local_config(state)
    with tempfile.TemporaryDirectory(dir=state) as tmp:
        work = Path(tmp)
        snapshot(state, work / DATABASE, portable=True)
        files = {
            DATABASE: (work / DATABASE).read_bytes(),
            "config.json": canonical_bytes({k: cfg[k] for k in CONFIG if k in cfg}),
        }
        store = LocalObjectStore(state / "objects")
        with database(state) as db:
            for d in {d for _, d in references(db)}:
                if store.exists(d):
                    files[d] = store.get(d)
                else:
                    require(
                        db.execute(
                            "SELECT 1 FROM gc_objects WHERE digest=? AND deleted_at IS NOT NULL",
                            (d,),
                        ).fetchone(),
                        "Missing evidence",
                    )
        manifest = {name: sha256_bytes(data) for name, data in files.items()}
        files["manifest.json"] = canonical_bytes(manifest)
        credentials = [
            p.read_bytes().strip()
            for p in (state / "evidence.key", state / "admin.token")
            if p.is_file()
        ]
        for data in files.values():
            scan(data)
            require(not any(k and k in data for k in credentials), "Local credential in snapshot")
        with (
            os.fdopen(os.open(path, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "wb") as stream,
            zipfile.ZipFile(stream, "w") as archive,
        ):
            for name, data in files.items():
                archive.writestr(name, data)
    return {"path": str(path), "sha256": digest(path), "entries": len(manifest)}


def restore(state, path, expected):
    require({p.name for p in state.iterdir()} <= {"daemon.lock"}, "Restore requires empty state")
    require(digest(path) == expected, "Snapshot checksum mismatch")
    with tempfile.TemporaryDirectory(dir=state) as tmp, zipfile.ZipFile(path) as archive:
        work = Path(tmp)
        names = archive.namelist()
        manifest = json.loads(archive.read("manifest.json"))
        require(
            len(names) == len(set(names))
            and set(names) == set(manifest) | {"manifest.json"}
            and "config.json" in manifest
            and len({DATABASE, LEGACY_DATABASE}.intersection(manifest)) == 1,
            "Invalid archive inventory",
        )
        store = LocalObjectStore(work / "objects")
        for name, checksum in manifest.items():
            data = archive.read(name)
            scan(data)
            require(sha256_bytes(data) == checksum, "Bad snapshot entry")
            if name in (DATABASE, LEGACY_DATABASE, "config.json"):
                target = DATABASE if name == LEGACY_DATABASE else name
                (work / target).write_bytes(data)
            else:
                require(name == checksum, "Unexpected archive entry")
                store.put(data)
        project = validate_snapshot(work)
        require(set(load_local_config(work)) <= CONFIG, "Unexpected configuration")
        save_secret(state / "paused", expected)
        for item in work.iterdir():
            item.rename(state / item.name)
    return {"paused": True, "project_id": project.project_id}


def pin(state, run_id, remove):
    with database(state) as db, db:
        require(
            db.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone(), "Unknown run"
        )
        if remove:
            db.execute("DELETE FROM pins WHERE run_id=?", (run_id,))
        else:
            store = LocalObjectStore(state / "objects")
            for r, d in references(db):
                if r == run_id:
                    require(store.verify(d), "Cannot pin missing evidence")
                    db.execute("DELETE FROM gc_objects WHERE digest=?", (d,))
            db.execute("INSERT OR IGNORE INTO pins VALUES (?)", (run_id,))
    return {"run_id": run_id, "pinned": not remove}


def resume(state, args):
    from forgecruise.api.auth import enroll
    from forgecruise.runtime import build_local_engine
    from forgecruise.vcs import build_vcs

    require((state / "paused").is_file(), "Expected paused restore")
    project = validate_snapshot(state)
    require(project.project_id == args.confirm_project, "Project mismatch")
    cfg = load_local_config(state)
    require(
        cfg["adapter"] == project.vcs_adapter and cfg["repo_path"] == project.repo_path,
        "Project adapter/path mismatch",
    )
    adapter = build_vcs(project, state)
    if project.vcs_adapter == "local-bare":
        from forgecruise.vcs.common import git, ref

        local = git(project.repo_path, "rev-parse", "--verify", ref(project.default_branch))
        require(args.expect_head == local, "Local target mismatch")
    snap = adapter.read_snapshot(project, project.default_branch)
    require(args.expect_head == snap.base_sha, "Remote target mismatch")
    with database(state) as db:
        merged = db.execute(
            "SELECT payload_json FROM merge_intents WHERE state='Merged' ORDER BY updated_at DESC"
        )
        for (row,) in merged:
            item = json.loads(row)
            if item["target_branch"] == project.default_branch:
                from forgecruise.vcs.common import git, oid

                git(
                    project.repo_path,
                    "merge-base",
                    "--is-ancestor",
                    oid(item["merge_commit_sha"]),
                    snap.base_sha,
                )
                break
    engine = build_local_engine(state)
    try:
        token = secrets.token_urlsafe(40)
        with engine.repo.transaction():
            enroll(
                engine, args.admin, args.git_identity, "admin", token=token, by="offline-restore"
            )
            save_secret(state / "admin.token", token)
    finally:
        engine.repo.close()
    (state / "paused").unlink()
    return {
        "paused": False,
        "project_id": project.project_id,
        "admin_file": str(state / "admin.token"),
    }


def release_digest(root):
    require(root.is_dir(), "Expected a release directory")
    files = {}
    for p in [root, *sorted(root.rglob("*"))]:
        require(
            not p.is_symlink() and not (p.stat().st_mode & 0o222) and (p.is_dir() or p.is_file()),
            "Release must be read-only without symlinks",
        )
        if p.is_file():
            files[str(p.relative_to(root))] = digest(p)
    require("bin/forgecruise" in files, "Missing release CLI")
    return sha256_bytes(canonical_bytes(files))


def switch(state, target):
    link = state / ("active-" + secrets.token_hex(8))
    link.symlink_to(target)
    link.replace(state / "active")


def rollback(state):
    slot = state / "rollback"
    require(slot.is_dir(), "No rollback checkpoint")
    info = json.loads((slot / "manifest.json").read_text())
    old = Path(info["previous"])
    require(
        release_digest(old) == info["digest"] and digest(slot / DATABASE) == info["backup"],
        "Checkpoint changed",
    )
    pause = state / "paused"
    if not pause.exists():
        save_secret(pause, "upgrade")
    require(pause.read_text().strip() == "upgrade", "Restore is pending")
    archive = state / ("archive-" + secrets.token_hex(6))
    archive.mkdir(mode=0o700)
    with database(state) as live, closing(sqlite3.connect(archive / DATABASE)) as copy:
        live.backup(copy)
        with database(slot) as saved:
            for table in ("members", "outbox_events"):
                require(
                    live.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                    == saved.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall(),
                    "Post-upgrade activity requires reconciliation before rollback",
                )
            saved.backup(live)
    switch(state, old)
    slot.rename(archive / "checkpoint")
    pause.unlink()
    return {"active": str(old), "archive": str(archive)}


def promote(state, release, expected):
    require(not (state / "paused").exists(), "Restore not yet approved")
    require((state / "active").is_symlink(), "Missing previous release symlink")
    old = (state / "active").resolve(strict=True)
    release = release.resolve(strict=True)
    require(release != old and release_digest(release) == expected, "Candidate checksum mismatch")
    slot = state / "rollback"
    require(not slot.exists(), "Retain previous checkpoint separately before promoting again")
    with tempfile.TemporaryDirectory(dir=state) as tmp:
        work = Path(tmp)
        saved = work / "checkpoint"
        saved.mkdir()
        snapshot(state, saved / DATABASE, portable=False)
        info = {
            "digest": release_digest(old),
            "previous": str(old),
            "candidate": expected,
            "backup": digest(saved / DATABASE),
        }
        (saved / "manifest.json").write_bytes(canonical_bytes(info))
        trial = work / "trial"
        trial.mkdir(mode=0o700)
        shutil.copyfile(saved / DATABASE, trial / DATABASE)
        shutil.copyfile(state / "config.json", trial / "config.json")
        env = {
            "PATH": os.defpath,
            "HOME": str(work),
            "FORGECRUISE_STATE_DIR": str(trial),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

        if os.environ.get("FORGECRUISE_IMAGE"):
            env["FORGECRUISE_IMAGE"] = os.environ["FORGECRUISE_IMAGE"]

        def run(*argv):
            try:
                subprocess.run(
                    argv,
                    env=env,
                    cwd=work,
                    check=True,
                    timeout=600,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise GateBlockedError("Release check failed") from exc

        # The frozen release owns the baseline and schema checks.
        run(old / "bin/verify-upgrade", release, trial)
        with database(trial) as migrated:
            require(
                migrated.execute("PRAGMA integrity_check").fetchone() == ("ok",)
                and not migrated.execute("PRAGMA foreign_key_check").fetchone(),
                "Migration integrity failure",
            )
        require(release_digest(release) == expected, "Candidate changed during verification")
        saved.rename(slot)
        save_secret(state / "paused", "upgrade")
        try:
            switch(state, release)
            run(state / "active/bin/forgecruise", "doctor", "--json")
            run(state / "active/bin/forgecruise", "sim", "l1", "--json")
            with database(trial) as migrated, database(state) as live:
                require(
                    migrated.execute("PRAGMA integrity_check").fetchone() == ("ok",)
                    and not migrated.execute("PRAGMA foreign_key_check").fetchone()
                    and project_of(migrated) == project_of(live),
                    "Invalid post-smoke database",
                )
                migrated.backup(live)
            (state / "paused").unlink()
        except BaseException:
            rollback(state)
            raise
    return {"active": str(release), "sha256": expected}


def handle(args):
    state = resolve_state_dir(args.state_dir)
    with exclusive(state):
        try:
            if args.op == "backup":
                result = backup(state, args.path)
            elif args.op == "restore":
                result = restore(state, args.path, args.sha256)
            elif args.op == "resume":
                result = resume(state, args)
            elif args.op == "pin":
                result = pin(state, args.run_id, args.remove)
            elif args.op == "gc":
                result = collect(state, datetime.now(UTC))
            elif args.op == "monitor":
                result = monitor(state, datetime.now(UTC))
                return result, 0 if result["healthy"] else 5
            elif args.op == "promote":
                result = promote(state, args.path, args.sha256)
            elif args.op == "digest":
                result = {"sha256": release_digest(args.path)}
            else:
                result = rollback(state)
        except (ValueError, TypeError, KeyError, sqlite3.Error, zipfile.BadZipFile) as exc:
            raise ValidationError("Invalid maintenance data") from exc
    return result, 0


def add_commands(subparsers, common):
    def command(group, name):
        parser = group.add_parser(name, parents=[common])
        parser.set_defaults(handler=handle, op=name)
        return parser

    command(subparsers, "backup").add_argument("path", type=Path)
    restore_parser = command(subparsers, "restore")
    restore_parser.add_argument("path", type=Path)
    restore_parser.add_argument("--sha256", required=True)
    resume_parser = command(subparsers, "resume")
    for flag in ("confirm-project", "expect-head", "admin", "git-identity"):
        resume_parser.add_argument("--" + flag, required=True)
    pin_parser = command(subparsers, "pin")
    pin_parser.add_argument("run_id")
    pin_parser.add_argument("--remove", action="store_true")
    command(subparsers, "gc")
    command(subparsers, "monitor")
    group = subparsers.add_parser("self-host", parents=[common]).add_subparsers(required=True)
    command(group, "digest").add_argument("path", type=Path)
    promote_parser = command(group, "promote")
    promote_parser.add_argument("path", type=Path)
    promote_parser.add_argument("--sha256", required=True)
    command(group, "rollback")
