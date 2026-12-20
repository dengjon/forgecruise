import argparse
import json
import zipfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from forgecruise import operations as ops
from forgecruise.errors import GateBlockedError, InfraError
from forgecruise.models import Candidate, Project, Run, RunState
from forgecruise.runtime import exclusive, save_local_config
from forgecruise.storage.object_store import LocalObjectStore
from forgecruise.storage.sqlite_repo import SQLiteRepository
from forgecruise.vcs.common import git


@pytest.fixture
def state(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    source = tmp_path / "source"
    git(tmp_path, "init", "-b", "main", str(source))
    git(
        source,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.org",
        "commit",
        "--allow-empty",
        "-m",
        "start",
    )
    repo = SQLiteRepository(state / ops.DATABASE)
    project = Project(project_id="p", name="P", repo_path=str(source), retention_recent_runs=1)
    repo.save_project(project)
    repo.close()
    save_local_config(
        state,
        dict(
            project_id="p",
            repo_path=str(source),
            default_branch="main",
            adapter="local-bare",
            provider="offline",
        ),
    )
    (state / "evidence.key").write_text("test-secret")
    (state / "admin.token").write_text("test-admin-token")
    with ops.database(state) as db, db:
        db.execute("INSERT INTO members VALUES ('old','old','admin','private-verifier','now')")
        now = datetime.now(UTC)
        db.execute("INSERT INTO plans VALUES ('plan','p',1,'x','{}',?)", (now.isoformat(),))
        store = LocalObjectStore(state / "objects")
        for i in range(3):
            key = str(i)
            time = now - timedelta(days=100 - i)
            db.execute(
                "INSERT INTO revisions VALUES (?,'plan','p',?,'x','x','{}',?)",
                (key, i, time.isoformat()),
            )
            run = Run(
                run_id=key,
                revision_id=key,
                revision_digest="r",
                plan_id="plan",
                project_id="p",
                state=RunState.MERGED,
                updated_at=time,
            )
            db.execute(
                "INSERT INTO runs VALUES (?,'p','plan',?,'Merged',1,1,?,?)",
                (key, key, run.model_dump_json(), time.isoformat()),
            )
            cand = Candidate(
                candidate_id=key,
                run_id=key,
                revision_id=key,
                head_sha="head",
                base_sha="base",
                local_merge_tree_sha="tree",
                patch_digest=store.put(key.encode()),
            )
            db.execute(
                "INSERT INTO candidates VALUES (?,?,1,?,?)",
                (key, key, cand.model_dump_json(), time.isoformat()),
            )
    return state


def test_retention_and_pin(state):
    now = datetime.now(UTC)
    store = LocalObjectStore(state / "objects")
    ops.pin(state, "0", False)
    assert not ops.collect(state, now)["deleted"]
    assert not ops.collect(state, now + timedelta(days=6))["deleted"]
    assert ops.collect(state, now + timedelta(days=7))["deleted"] == [ops.sha256_bytes(b"1")]
    assert len(store.list_digests()) == 2
    assert store.verify(ops.sha256_bytes(b"2"))
    with pytest.raises(GateBlockedError):
        ops.pin(state, "1", False)
    ops.pin(state, "0", True)
    assert not ops.collect(state, now + timedelta(days=8))["deleted"]


def test_snapshot_restore(state, tmp_path):
    path = tmp_path / "backup.zip"
    result = ops.backup(state, path)
    with zipfile.ZipFile(path) as archive:
        content = b"".join(archive.read(n) for n in archive.namelist())
    assert all(x not in content for x in (b"private-verifier", b"test-secret", b"test-admin-token"))
    target = tmp_path / "restore"
    with exclusive(target):
        with pytest.raises(GateBlockedError, match="checksum"):
            ops.restore(target, path, "bad")
        assert ops.restore(target, path, result["sha256"])["paused"]
        assert (target / "paused").exists() and not (target / "admin.token").exists()
        with pytest.raises(GateBlockedError, match="empty"):
            ops.restore(target, path, result["sha256"])
        args = SimpleNamespace(
            confirm_project="p", expect_head="bad", admin="new", git_identity="new"
        )
        with pytest.raises(GateBlockedError, match="target"):
            ops.resume(target, args)
        assert (target / "paused").exists()
        args.expect_head = git(tmp_path / "source", "rev-parse", "HEAD")
        assert not ops.resume(target, args)["paused"]
        assert not (target / "paused").exists()
        assert (target / "admin.token").stat().st_mode & 0o777 == 0o600


def test_restore_legacy_snapshot(state, tmp_path):
    source = tmp_path / "backup.zip"
    ops.backup(state, source)
    legacy = tmp_path / "legacy.zip"
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(legacy, "w") as archive:
        manifest = json.loads(original.read("manifest.json"))
        for name in manifest:
            target = "planferry.db" if name == ops.DATABASE else name
            archive.writestr(target, original.read(name))
        manifest["planferry.db"] = manifest.pop(ops.DATABASE)
        archive.writestr("manifest.json", json.dumps(manifest))
    target = tmp_path / "restored"
    with exclusive(target):
        assert ops.restore(target, legacy, ops.digest(legacy))["project_id"] == "p"
        assert (target / "forgecruise.db").is_file()
        assert not (target / "planferry.db").exists()


def test_secret_and_unfinished_work_rejected(state, tmp_path):
    path = tmp_path / "x"
    with ops.database(state) as db, db:
        db.execute("UPDATE runs SET state='Queued'")
    with pytest.raises(GateBlockedError, match="Drain"):
        ops.backup(state, path)
    with ops.database(state) as db, db:
        db.execute("UPDATE runs SET state='Closed'")
        db.execute("UPDATE plans SET payload_json='password=credential123456'")
    with pytest.raises(GateBlockedError, match="credential"):
        ops.backup(state, path)
    assert not path.exists()


def test_commands_and_lock(state):
    parser = argparse.ArgumentParser()
    parser.set_defaults(state_dir=state)
    ops.add_commands(parser.add_subparsers(), argparse.ArgumentParser(add_help=False))
    args = parser.parse_args(["pin", "0"])
    with exclusive(state), pytest.raises(InfraError):
        args.handler(args)
    assert args.handler(args)[0]["pinned"]


@pytest.mark.parametrize("success", [True, False])
def test_switch_and_rollback(state, tmp_path, success):
    old = tmp_path / "old"
    new = tmp_path / "new"
    for root in (old, new):
        folder = root / "bin"
        folder.mkdir(parents=True)
        for name in ("forgecruise", "verify-upgrade"):
            script = folder / name
            script.write_text("#!/bin/sh\nexit " + ("0" if root == old or success else "1") + "\n")
            script.chmod(0o555)
        folder.chmod(0o555)
        root.chmod(0o555)
    try:
        (state / "active").symlink_to(old)
        if success:
            ops.promote(state, new, ops.release_digest(new))
            assert (state / "active").resolve() == new
            ops.rollback(state)
        else:
            with pytest.raises(GateBlockedError, match="check failed"):
                ops.promote(state, new, ops.release_digest(new))
        assert (state / "active").resolve() == old
        assert list(state.glob("archive-*/forgecruise.db"))
    finally:
        for root in (old, new):
            root.chmod(0o700)
            (root / "bin").chmod(0o700)


def test_rotation_and_monitoring(state):
    now = datetime.now(UTC)
    with ops.database(state) as db, db:
        db.execute("UPDATE members SET issued=?", ((now - timedelta(days=90)).isoformat(),))
    assert ops.monitor(state, now)["alerts"] == ["rotate:old"]


def test_archive_validation(state, tmp_path):
    good = tmp_path / "good"
    bad = tmp_path / "bad"
    ops.backup(state, good)
    with zipfile.ZipFile(good) as source, zipfile.ZipFile(bad, "w") as dst:
        for name in source.namelist():
            dst.writestr(name, b"broken" if name == ops.DATABASE else source.read(name))
    target = tmp_path / "target"
    with exclusive(target), pytest.raises(GateBlockedError, match="entry"):
        ops.restore(target, bad, ops.digest(bad))
    assert not (target / ops.DATABASE).exists()
