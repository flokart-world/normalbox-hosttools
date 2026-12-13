import errno
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .errors import CommandError
from .terminal_text import quote_untrusted_path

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
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as open_error:
        # O_NOFOLLOW alone makes the open of a link fail with ELOOP. With
        # O_DIRECTORY, Linux reports ENOTDIR first.
        if open_error.errno == errno.ENOTDIR:
            raise CommandError(
                f"{quote_untrusted_path(path)} must be a directory and not a symbolic link"
            ) from None
        raise CommandError(
            f"cannot open {quote_untrusted_path(path)}: {open_error.strerror}"
        ) from None
    try:
        yield fd
    finally:
        os.close(fd)


@dataclass(frozen=True, kw_only=True)
class RegularFile:
    data: bytes
    status: os.stat_result


class _EntryOpenError(Exception):
    """An entry cannot be opened. The message is the reason, without the path."""


class _RefusedTypeError(Exception):
    def __init__(self, mode: int) -> None:
        super().__init__(mode)
        self.mode = mode


@dataclass(frozen=True, kw_only=True)
class _OpenEntry:
    """A regular file or a directory that is open for reading."""

    read_fd: int
    status: os.stat_result

    @property
    def is_directory(self) -> bool:
        return stat.S_ISDIR(self.status.st_mode)


_REGULAR_FILE = frozenset({stat.S_IFREG})
_REGULAR_FILE_OR_DIRECTORY = frozenset({stat.S_IFREG, stat.S_IFDIR})


@contextmanager
def _open_entry(
    path: Path | str, *, allowed_types: frozenset[int], follow_links: bool, dir_fd: int | None
) -> Iterator[_OpenEntry]:
    """Yields the entry `path`, whose type must be in `allowed_types`.

    `allowed_types` holds file types such as stat.S_IFREG. The descriptor of
    the entry is open for reading until the block ends. The status and the
    descriptor belong to the same entry, also when another process replaces
    `path` during the call.

    Raises _RefusedTypeError with the mode of the entry when the entry has
    another type. The function does not open such an entry for reading, so
    it does not call the driver of a device and does not block on a FIFO.

    Raises _EntryOpenError when the entry cannot be opened.
    """
    flags = os.O_PATH
    if not follow_links:
        flags |= os.O_NOFOLLOW
    try:
        # For O_PATH, do_dentry_open in fs/open.c of Linux 6.18 returns
        # before it calls the operation `open` of the file. For a character
        # device, that operation is chrdev_open in fs/char_dev.c, which
        # calls the driver.
        path_fd = os.open(path, flags, dir_fd=dir_fd)
    except OSError as open_error:
        raise _EntryOpenError(open_error.strerror) from None
    try:
        status = os.fstat(path_fd)
        if stat.S_IFMT(status.st_mode) not in allowed_types:
            raise _RefusedTypeError(status.st_mode)
        try:
            # The link refers to the file of `path_fd` itself, and Linux does
            # not resolve it as a path ("Magic links" in symlink(7)). So
            # this call opens that file, and not the entry that `path` names
            # now.
            read_fd = os.open(f"/proc/self/fd/{path_fd}", os.O_RDONLY)
        except FileNotFoundError:
            # The link is what is missing, because a magic link also reaches
            # a file that was removed ("Magic links" in symlink(7)).
            raise _EntryOpenError("/proc/self/fd is missing, and normalbox needs it") from None
        except OSError as open_error:
            # The error names the link, which means nothing to the user.
            raise _EntryOpenError(open_error.strerror) from None
        try:
            yield _OpenEntry(read_fd=read_fd, status=status)
        finally:
            os.close(read_fd)
    finally:
        os.close(path_fd)


def read_regular_file(
    path: Path, *, limit: int, follow_links: bool, dir_fd: int | None = None
) -> RegularFile:
    """Returns the content of `path` and the status of the file.

    The status comes from the file that is read, so a replacement of the
    path cannot change what the caller checks.
    """
    try:
        with (
            _open_entry(
                path, allowed_types=_REGULAR_FILE, follow_links=follow_links, dir_fd=dir_fd
            ) as entry,
            # The first context closes the descriptor, so the reader must
            # leave it open.
            os.fdopen(entry.read_fd, "rb", closefd=False) as reader,
        ):
            data = reader.read(limit + 1)
    except _RefusedTypeError as refused_type:
        if stat.S_ISLNK(refused_type.mode):
            raise CommandError(
                f"{quote_untrusted_path(path)} must not be a symbolic link"
            ) from None
        raise CommandError(f"{quote_untrusted_path(path)} must be a regular file") from None
    except _EntryOpenError as open_error:
        raise CommandError(f"cannot open {quote_untrusted_path(path)}: {open_error}") from None
    if len(data) > limit:
        raise CommandError(f"{quote_untrusted_path(path)} is larger than {limit} bytes")
    return RegularFile(data=data, status=entry.status)


@dataclass(frozen=True, kw_only=True)
class CopyQuota:
    max_bytes: int
    max_entries: int
    max_depth: int


def _copy_file(source: _OpenEntry, *, target_path: Path, remaining_byte_count: int) -> int | None:
    """Copies the regular file `source` to `target_path`.

    Returns the size of the file, or None when the file holds more than
    `remaining_byte_count` bytes.
    """
    size = 0
    with open(target_path, "xb") as target_file:
        os.fchmod(target_file.fileno(), stat.S_IMODE(source.status.st_mode))
        # The size is counted as the data is read, because the file can
        # grow during the copy.
        while chunk := os.read(source.read_fd, _COPY_CHUNK_SIZE):
            size += len(chunk)
            if size > remaining_byte_count:
                return None
            target_file.write(chunk)
    return size


@dataclass(kw_only=True)
class _OpenDirectory:
    fd: int
    source_path: Path
    target_dir: Path
    names: Iterator[str]
    # Empty for the first level, whose descriptor the caller closes.
    scope: ExitStack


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
            scope=ExitStack(),
        )
    ]
    try:
        while stack:
            current = stack[-1]
            name = next(current.names, None)
            if name is None:
                # The caller chooses the mode of `target_dir`.
                if len(stack) > 1:
                    os.chmod(current.target_dir, stat.S_IMODE(os.fstat(current.fd).st_mode))
                stack.pop().scope.close()
                continue
            entry_path = current.source_path / name
            quoted_entry_path = quote_untrusted_path(entry_path)
            copied_entry_count += 1
            if copied_entry_count > quota.max_entries:
                raise CommandError(
                    f"{quote_untrusted_path(source_path)} has more than {quota.max_entries} entries"
                )
            try:
                with ExitStack() as entry_scope:
                    entry = entry_scope.enter_context(
                        _open_entry(
                            name,
                            allowed_types=_REGULAR_FILE_OR_DIRECTORY,
                            follow_links=False,
                            dir_fd=current.fd,
                        )
                    )
                    if entry.is_directory:
                        if len(stack) > quota.max_depth:
                            raise CommandError(
                                f"{quoted_entry_path} is deeper than {quota.max_depth} levels"
                            )
                        names = sorted(os.listdir(entry.read_fd))
                        stack.append(
                            _OpenDirectory(
                                fd=entry.read_fd,
                                source_path=entry_path,
                                target_dir=current.target_dir / name,
                                names=iter(names),
                                scope=entry_scope.pop_all(),
                            )
                        )
                        os.mkdir(current.target_dir / name, mode=PRIVATE_DIR_MODE)
                    else:
                        size = _copy_file(
                            entry,
                            target_path=current.target_dir / name,
                            remaining_byte_count=quota.max_bytes - copied_byte_count,
                        )
                        if size is None:
                            raise CommandError(
                                f"{quoted_entry_path} makes the copy larger than"
                                f" {quota.max_bytes} bytes"
                            )
                        copied_byte_count += size
            except _RefusedTypeError:
                raise CommandError(
                    f"{quoted_entry_path} must be a regular file or a directory"
                ) from None
            except _EntryOpenError as open_error:
                raise CommandError(f"cannot open {quoted_entry_path}: {open_error}") from None
    finally:
        for pending in stack:
            pending.scope.close()


def copy_directory(dir_fd: int, *, source_path: Path, target_dir: Path, quota: CopyQuota) -> None:
    """Copies the content of the directory `dir_fd` into the empty directory `target_dir`.

    `source_path` names the directory `dir_fd` in errors. The copy keeps the
    permission bits and follows no symbolic link, so a file outside the
    directory is never copied.
    """
    try:
        _copy_tree(dir_fd, source_path=source_path, target_dir=target_dir, quota=quota)
    except OSError as copy_error:
        raise CommandError(
            f"cannot copy {quote_untrusted_path(source_path)}: {copy_error}"
        ) from None


def make_private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, PRIVATE_DIR_MODE)


def write_atomically(text: str, *, path: Path, mode: int) -> None:
    """Replaces `path` with a file that holds `text` and has `mode`.

    A reader sees either the old file or the new file, and never a part of
    the new file.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        try:
            # If os.fdopen fails before it creates the FileIO, it does not
            # close fd. If it fails after that, it closes fd (_io_open_impl in
            # Modules/_io/_iomodule.c of CPython 3.13.5). This function
            # cannot tell which case happened, so it passes closefd=False and
            # closes fd itself.
            with os.fdopen(fd, "w", closefd=False) as tmp_file:
                os.fchmod(fd, mode)
                tmp_file.write(text)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
