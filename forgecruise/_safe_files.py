"""Directory-relative I/O for mutable files inside Git checkouts."""

import os
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path


@contextmanager
def _parent(root: Path, relative: Path, *, create: bool) -> Iterator[int]:
    if relative.is_absolute() or ".." in relative.parts or not relative.name:
        raise ValueError("Expected a checkout-relative filename")
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for name in relative.parts[:-1]:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(name, dir_fd=fd)
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def read_checked(root: Path, relative: Path) -> bytes | None:
    try:
        with _parent(root, relative, create=False) as parent:
            fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError("Expected regular checkout file")
                return stream.read()
    except FileNotFoundError:
        return None


def replace_checked(root: Path, relative: Path, data: bytes) -> None:
    with _parent(root, relative, create=True) as parent:
        with suppress(FileNotFoundError):
            if not stat.S_ISREG(
                os.stat(relative.name, dir_fd=parent, follow_symlinks=False).st_mode
            ):
                raise OSError("Unsafe checkout file")
        tmp = f".fc-{secrets.token_hex(12)}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            os.replace(tmp, relative.name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=parent)
