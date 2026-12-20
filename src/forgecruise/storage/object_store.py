"""Content-addressed SHA-256 object store (immutable, read-only on disk + in-memory for L0)."""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

from forgecruise.canonical import sha256_bytes
from forgecruise.errors import EvidenceInvalidError, NotFoundError, ValidationError


def _parse_digest(digest: str) -> str:
    if not digest.startswith("sha256:"):
        raise ValidationError(f"Unsupported digest format: {digest!r}")
    hex_part = digest.split(":", 1)[1]
    if len(hex_part) != 64 or any(c not in "0123456789abcdef" for c in hex_part):
        raise ValidationError(f"Invalid sha256 hex digest: {digest!r}")
    return hex_part


class LocalObjectStore:
    """Filesystem content-addressed object store with immutable 0444 files."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self._objects_dir = self.root / "sha256"
        self._objects_dir.mkdir(parents=True, exist_ok=True)

    def _object_path(self, digest: str) -> Path:
        hex_part = _parse_digest(digest)
        return self._objects_dir / hex_part[:2] / hex_part

    def put(self, data: bytes, media_type: str = "application/octet-stream") -> str:
        del media_type
        digest = sha256_bytes(data)
        target = self._object_path(digest)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if not self.verify(digest):
                raise EvidenceInvalidError(
                    f"Existing object at {digest} failed integrity verification",
                    details={"digest": digest},
                )
            return digest

        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            actual_digest = sha256_bytes(tmp_path.read_bytes())
            if actual_digest != digest:
                raise EvidenceInvalidError(
                    "Written object failed post-write SHA-256 verification",
                    details={"expected": digest, "actual": actual_digest},
                )
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
            os.replace(tmp_path, target)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return digest

    def get(self, digest: str) -> bytes:
        target = self._object_path(digest)
        if not target.exists():
            raise NotFoundError(f"Object not found: {digest}", details={"digest": digest})
        data = target.read_bytes()
        actual = sha256_bytes(data)
        if actual != digest:
            raise EvidenceInvalidError(
                f"Object integrity mismatch for {digest}",
                details={"expected": digest, "actual": actual},
            )
        return data

    def exists(self, digest: str) -> bool:
        try:
            return self._object_path(digest).exists()
        except ValidationError:
            return False

    def verify(self, digest: str) -> bool:
        try:
            target = self._object_path(digest)
        except ValidationError:
            return False
        if not target.exists():
            return False
        return sha256_bytes(target.read_bytes()) == digest

    def delete(self, digest: str) -> bool:
        target = self._object_path(digest)
        if not target.exists():
            return False
        os.chmod(target, stat.S_IWUSR | stat.S_IRUSR)
        target.unlink()
        return True

    def list_digests(self) -> list[str]:
        digests: list[str] = []
        if not self._objects_dir.exists():
            return digests
        for bucket in sorted(self._objects_dir.iterdir()):
            if not bucket.is_dir():
                continue
            for item in sorted(bucket.iterdir()):
                if item.is_file() and not item.name.startswith(".tmp-"):
                    digests.append(f"sha256:{item.name}")
        return digests


class InMemoryObjectStore:
    """In-memory content-addressed object store for L0 deterministic simulations."""

    def __init__(self) -> None:
        self._objects: dict[str, bytes] = {}

    def put(self, data: bytes, media_type: str = "application/octet-stream") -> str:
        del media_type
        digest = sha256_bytes(data)
        if digest not in self._objects:
            self._objects[digest] = bytes(data)
        return digest

    def get(self, digest: str) -> bytes:
        _parse_digest(digest)
        if digest not in self._objects:
            raise NotFoundError(f"Object not found: {digest}", details={"digest": digest})
        data = self._objects[digest]
        actual = sha256_bytes(data)
        if actual != digest:
            raise EvidenceInvalidError(
                f"Object integrity mismatch for {digest}",
                details={"expected": digest, "actual": actual},
            )
        return data

    def exists(self, digest: str) -> bool:
        return digest in self._objects

    def verify(self, digest: str) -> bool:
        data = self._objects.get(digest)
        if data is None:
            return False
        return sha256_bytes(data) == digest

    def delete(self, digest: str) -> bool:
        return self._objects.pop(digest, None) is not None

    def list_digests(self) -> list[str]:
        return sorted(self._objects.keys())

    def corrupt(self, digest: str, bad_data: bytes) -> None:
        """Fault-injection helper for verifying corruption detection in L0 tests."""
        if digest in self._objects:
            self._objects[digest] = bad_data
