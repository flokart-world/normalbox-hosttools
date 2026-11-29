"""Reads and writes the files of the host tools."""

import errno
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .errors import CommandError

PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600


def differs_from_real_path(path: Path) -> bool:
    """Returns whether the real path of `path` differs from `path`.

    For an absolute path without '.', '..' or '//', a difference means that
    the path is or contains a symbolic link.
    """
    return os.path.realpath(path) != os.fspath(path)


@contextmanager
def open_directory(path: Path) -> Iterator[int]:
    """Opens the directory `path` and yields its file descriptor.

    Raises CommandError when the directory cannot be opened, or when the last
    part of the path is a symbolic link.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as open_error:
        # O_NOFOLLOW alone makes the open of a link fail with ELOOP. With
        # O_DIRECTORY, Linux reports ENOTDIR first.
        if open_error.errno == errno.ENOTDIR:
            raise CommandError(f"{path} must be a directory and not a symbolic link") from None
        raise CommandError(f"cannot open {path}: {open_error}") from None
    try:
        yield fd
    finally:
        os.close(fd)


@dataclass(frozen=True)
class RegularFile:
    """The content of a regular file and the status of the opened file."""

    data: bytes
    status: os.stat_result


def read_regular_file(
    path: Path, *, limit: int, follow_links: bool, dir_fd: int | None = None
) -> RegularFile:
    """Returns the content of `path` and the status of the file.

    The status comes from the opened file, so a replacement of the path after
    the open cannot change what the caller checks. A relative `path` is
    opened in the directory of `dir_fd`.

    Raises CommandError when the file cannot be opened, is not a regular file
    or is larger than `limit` bytes. When `follow_links` is false, it also
    raises CommandError when the last part of the path is a symbolic link.
    """
    flags = os.O_RDONLY | os.O_NONBLOCK
    if not follow_links:
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, dir_fd=dir_fd)
    except OSError as open_error:
        if not follow_links and open_error.errno == errno.ELOOP:
            raise CommandError(f"{path} must not be a symbolic link") from None
        raise CommandError(f"cannot open {path}: {open_error}") from None
    # The type check comes before os.fdopen, because os.fdopen raises
    # IsADirectoryError for a directory.
    try:
        status = os.fstat(fd)
        if not stat.S_ISREG(status.st_mode):
            raise CommandError(f"{path} must be a regular file")
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as opened:
        data = opened.read(limit + 1)
    if len(data) > limit:
        raise CommandError(f"{path} is larger than {limit} bytes")
    return RegularFile(data=data, status=status)


def make_private_directory(path: Path) -> None:
    """Creates the directory `path`, if needed, and gives only its owner access."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, PRIVATE_DIR_MODE)


def write_atomically(path: Path, text: str, *, mode: int) -> None:
    """Replaces `path` with a file that holds `text` and has `mode`.

    A reader sees either the old file or the new file, and never a part of
    the new file.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as tmp_file:
            os.fchmod(tmp_file.fileno(), mode)
            tmp_file.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
