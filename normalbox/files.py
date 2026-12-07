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

_COPY_CHUNK_SIZE = 1024 * 1024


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


@dataclass(frozen=True, kw_only=True)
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


@dataclass(frozen=True, kw_only=True)
class CopyQuota:
    """The largest tree that copy_directory copies."""

    max_bytes: int
    max_entries: int
    max_depth: int


def _open_entry(name: str, *, dir_fd: int, entry_path: Path, flags: int) -> int:
    try:
        # O_NONBLOCK prevents os.open from blocking when the entry has become
        # a FIFO after the lstat.
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | flags, dir_fd=dir_fd)
    except OSError as open_error:
        raise CommandError(f"cannot open {entry_path}: {open_error}") from None


@dataclass(kw_only=True)
class _OpenDirectory:
    fd: int
    source_path: Path
    target_dir: Path
    names: Iterator[str]


def _copy_file(name: str, *, directory: _OpenDirectory, remaining_byte_count: int) -> int | None:
    """Copies the regular file `name` of `directory` to its target.

    Returns the size of the file, or None when the file holds more than
    `remaining_byte_count` bytes.
    """
    entry_path = directory.source_path / name
    fd = _open_entry(name, dir_fd=directory.fd, entry_path=entry_path, flags=0)
    with os.fdopen(fd, "rb") as source_file:
        # The type is checked on the opened file, because the entry can be
        # replaced after the lstat of the caller.
        status = os.fstat(fd)
        if not stat.S_ISREG(status.st_mode):
            raise CommandError(f"{entry_path} must be a regular file or a directory")
        size = 0
        with open(directory.target_dir / name, "xb") as target_file:
            os.fchmod(target_file.fileno(), stat.S_IMODE(status.st_mode))
            # The size is counted as the data is read, because the file can
            # grow after the fstat.
            while chunk := source_file.read(_COPY_CHUNK_SIZE):
                size += len(chunk)
                if size > remaining_byte_count:
                    return None
                target_file.write(chunk)
    return size


def _copy_tree(dir_fd: int, *, source_path: Path, target_dir: Path, quota: CopyQuota) -> None:
    copied_byte_count = 0
    copied_entry_count = 0
    # The stack holds 1 open directory for each level, so the depth limit
    # also limits the open descriptors.
    stack = [
        _OpenDirectory(
            fd=dir_fd,
            source_path=source_path,
            target_dir=target_dir,
            names=iter(sorted(os.listdir(dir_fd))),
        )
    ]
    try:
        while stack:
            current = stack[-1]
            name = next(current.names, None)
            if name is None:
                if len(stack) > 1:
                    os.chmod(current.target_dir, stat.S_IMODE(os.fstat(current.fd).st_mode))
                    os.close(current.fd)
                stack.pop()
                continue
            entry_path = current.source_path / name
            copied_entry_count += 1
            if copied_entry_count > quota.max_entries:
                raise CommandError(f"{source_path} has more than {quota.max_entries} entries")
            try:
                # The lstat selects the type in the normal case, so that a
                # device or a FIFO is not opened. The opens below check the
                # type again, because the entry can be replaced after it.
                entry_mode = os.stat(name, dir_fd=current.fd, follow_symlinks=False).st_mode
            except OSError as stat_error:
                raise CommandError(f"cannot read {entry_path}: {stat_error}") from None
            if stat.S_ISREG(entry_mode):
                size = _copy_file(
                    name,
                    directory=current,
                    remaining_byte_count=quota.max_bytes - copied_byte_count,
                )
                if size is None:
                    raise CommandError(
                        f"{entry_path} makes the copy larger than {quota.max_bytes} bytes"
                    )
                copied_byte_count += size
            elif stat.S_ISDIR(entry_mode):
                if len(stack) > quota.max_depth:
                    raise CommandError(f"{entry_path} is deeper than {quota.max_depth} levels")
                # O_DIRECTORY makes the open fail when the entry has become
                # another type after the lstat.
                entry_fd = _open_entry(
                    name, dir_fd=current.fd, entry_path=entry_path, flags=os.O_DIRECTORY
                )
                try:
                    names = sorted(os.listdir(entry_fd))
                except BaseException:
                    os.close(entry_fd)
                    raise
                stack.append(
                    _OpenDirectory(
                        fd=entry_fd,
                        source_path=entry_path,
                        target_dir=current.target_dir / name,
                        names=iter(names),
                    )
                )
                os.mkdir(current.target_dir / name, mode=PRIVATE_DIR_MODE)
            else:
                raise CommandError(f"{entry_path} must be a regular file or a directory")
    finally:
        # The descriptor of the first level belongs to the caller.
        for pending in stack[1:]:
            os.close(pending.fd)


def copy_directory(dir_fd: int, *, source_path: Path, target_dir: Path, quota: CopyQuota) -> None:
    """Copies the content of the directory `dir_fd` into the empty directory `target_dir`.

    `source_path` names the directory `dir_fd` in errors. The copy keeps the permission bits
    and follows no symbolic link, so a file outside the directory is never
    copied.

    Raises CommandError in the following cases:
    - An entry cannot be read, or is not a regular file or a directory.
    - The tree is larger than `quota`.
    - The copy cannot be written.
    """
    try:
        _copy_tree(dir_fd, source_path=source_path, target_dir=target_dir, quota=quota)
    except OSError as copy_error:
        raise CommandError(f"cannot copy {source_path}: {copy_error}") from None


def make_private_directory(path: Path) -> None:
    """Creates the directory `path`, if needed, and gives only its owner access."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, PRIVATE_DIR_MODE)


def write_atomically(text: str, *, path: Path, mode: int) -> None:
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
