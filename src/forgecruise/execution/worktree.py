"""Disposable Git worktrees. Only the checked out files enter a container."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from forgecruise.canonical import sha256_bytes
from forgecruise.errors import InfraError, PatchConflictError, ProtectedPathViolationError
from forgecruise.invariants import normalize_repo_path, paths_overlap
from forgecruise.models import Candidate, PlanRevision

MAX_PATCH = 8 * 1024**2
GIT = [
    "git",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "protocol.allow=never",
    "-c",
    "credential.helper=",
]
ENV = {
    "PATH": "/usr/bin:/bin",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_LITERAL_PATHSPECS": "1",
    "GIT_AUTHOR_NAME": "ForgeCruise",
    "GIT_AUTHOR_EMAIL": "agent@forgecruise.invalid",
    "GIT_COMMITTER_NAME": "ForgeCruise",
    "GIT_COMMITTER_EMAIL": "agent@forgecruise.invalid",
}


def git(cwd: Path, *args: str, data: bytes = b"", env: dict[str, str] = ENV) -> bytes:
    try:
        return subprocess.run(
            [*GIT, *args], cwd=cwd, input=data, env=env, capture_output=True, check=True, timeout=60
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise InfraError(f"Git {args[0]} failed in isolated worktree") from exc


def sha(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value):
        raise ProtectedPathViolationError("Expected a full Git object ID")
    return value


def safe_path(name: str) -> str:
    if (
        name != normalize_repo_path(name)
        or not name.isprintable()
        or any(
            part.casefold()
            in {
                ".git",
                ".gitmodules",
                ".ssh",
                ".netrc",
                ".aws",
                ".npmrc",
                ".env",
                "id_rsa",
                "id_ed25519",
            }
            for part in name.split("/")
        )
    ):
        raise ProtectedPathViolationError("Unsafe file or credential path in checkout")
    return name


def permitted(paths: list[str], rev: PlanRevision, allowed: list[str] | None = None) -> None:
    for path in paths:
        safe_path(path)
        if allowed is not None and not any(
            path == p or (p.endswith("/") and path.startswith(p)) for p in allowed
        ):
            raise ProtectedPathViolationError(f"Undeclared write to {path!r}")
        if path not in rev.approved_paths and any(
            paths_overlap(path, p) for p in rev.protected_paths
        ):
            raise ProtectedPathViolationError(f"Protected path changed: {path!r}")


class Tree:
    def __init__(self, root: Path, env: dict[str, str], base: str):
        self.root, self.env, self.base = root, env, base

    def git(self, *args: str, data: bytes = b"") -> bytes:
        return git(self.root, *args, data=data, env=self.env)

    def text(self, *args: str) -> str:
        return self.git(*args).decode().strip()

    def stage(self, patch: bytes) -> None:
        if not patch or len(patch) > MAX_PATCH:
            raise ProtectedPathViolationError("Empty or oversize patch")
        try:
            self.git("apply", "--cached", "--whitespace=nowarn", "-", data=patch)
        except InfraError as exc:
            error = exc.__cause__
            if not isinstance(error, subprocess.CalledProcessError):
                raise
            if error.returncode == 1 and any(
                message in error.stderr
                for message in (
                    b"patch does not apply",
                    b"already exists in index",
                    b"does not exist in index",
                )
            ):
                raise PatchConflictError("Patch conflicts with locked baseline") from exc
            raise ProtectedPathViolationError("Invalid or unsafe patch") from exc

    def checkout(self) -> str:
        # Inspect index before placing a single file on disk. Never check out links.
        for entry in self.git("ls-files", "--stage", "-z").split(b"\0")[:-1]:
            mode, name = entry.split(b"\t", 1)
            if not mode.startswith((b"100644 ", b"100755 ")):
                raise ProtectedPathViolationError("Symbolic links and submodules are forbidden")
            safe_path(os.fsdecode(name))
        self.git("checkout-index", "--all")
        return self.text("write-tree")

    def capture(
        self, source: str, rev: PlanRevision, allowed: list[str]
    ) -> tuple[bytes, list[str]]:
        # Inspect ignored files too. Never run Git over attacker-supplied special files.
        def fail(error: OSError) -> None:
            raise ProtectedPathViolationError("Unreadable checkout") from error

        for directory, dirs, files in os.walk(self.root, onerror=fail):
            for name in dirs + files:
                path = Path(directory) / name
                safe_path(path.relative_to(self.root).as_posix())
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ProtectedPathViolationError("Link or special file in workspace")
                if info.st_size > MAX_PATCH and name in files:
                    raise ProtectedPathViolationError("Oversize file in workspace")
        self.git("status", "--porcelain", "-z")
        self.git("add", "--force", "--all", "--", ".")
        paths = self.changed(source)
        permitted(paths, rev, allowed)
        return self.patch(source), paths

    def changed(self, source: str) -> list[str]:
        return [
            os.fsdecode(p)
            for p in self.git(
                "diff", "--cached", "--no-renames", "--name-only", "-z", source
            ).split(b"\0")[:-1]
        ]

    def patch(self, source: str) -> bytes:
        patch = self.git(
            "diff",
            "--cached",
            "--binary",
            "--full-index",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            source,
        )
        if len(patch) > MAX_PATCH or b"\nGIT binary patch\n" in patch:
            raise ProtectedPathViolationError("Binary or oversize change")
        return patch

    def candidate(self, candidate: Candidate, patch: bytes, rev: PlanRevision) -> list[str]:
        if sha256_bytes(patch) != candidate.patch_digest:
            raise ProtectedPathViolationError("Patch digest mismatch")
        try:
            self.stage(patch)
        except PatchConflictError as exc:
            # This patch was generated on this exact base and must reproduce its tree.
            raise ProtectedPathViolationError("Candidate cannot reproduce locked tree") from exc
        paths = self.changed(self.base)
        permitted(paths, rev)
        head = sha(candidate.head_sha)
        if (
            self.text("write-tree") != candidate.local_merge_tree_sha
            or self.text("show", "-s", "--format=%T %P", head)
            != f"{candidate.local_merge_tree_sha} {self.base}"
            or self.patch(self.base) != patch
        ):
            raise ProtectedPathViolationError("Candidate tree or parent mismatch")
        return paths


@contextmanager
def worktree(repo: Path, state: Path, base: str) -> Iterator[Tree]:
    """Keep source config, hooks, refs and index entirely outside the temporary repository."""
    sha(base)
    objects = (
        git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects").decode().strip()
    )
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=state, prefix="fc-") as temp:
        path = Path(temp).resolve()
        root = path / "work"
        meta = path / "meta"
        fmt = "sha1" if len(base) == 40 else "sha256"
        git(path, "init", "--bare", "--template=", f"--object-format={fmt}", str(meta))
        (meta / "info").mkdir(exist_ok=True)
        (meta / "info/attributes").write_text(
            "* -text -ident -filter !diff !working-tree-encoding\n"
        )
        env = {**ENV, "GIT_OBJECT_DIRECTORY": objects}
        git(meta, "worktree", "add", "--no-checkout", "--detach", str(root), base, env=env)
        # Use explicit GIT_DIR after removing Git's pointer, never mount the metadata.
        pointer = root / ".git"
        git_dir = pointer.read_text().strip().removeprefix("gitdir: ")
        pointer.unlink()
        tree = Tree(root, {**env, "GIT_WORK_TREE": str(root), "GIT_DIR": git_dir}, base)
        tree.git("read-tree", base)
        yield tree
