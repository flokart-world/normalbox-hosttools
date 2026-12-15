"""Checks the paths of the host that the box mounts and can write."""

import os
import stat
from pathlib import Path

from .errors import CommandError
from .terminal_text import quote_untrusted_path

_GROUP_AND_OTHERS = stat.S_IRWXG | stat.S_IRWXO


def _has_nosuid_and_nodev(mount_flags: int) -> bool:
    return bool(mount_flags & os.ST_NOSUID) and bool(mount_flags & os.ST_NODEV)


def _is_private(directory: Path) -> bool:
    status = directory.stat()
    return status.st_uid in (0, os.geteuid()) and not status.st_mode & _GROUP_AND_OTHERS


def _has_private_ancestor(path: Path) -> bool:
    return any(_is_private(ancestor) for ancestor in path.parents)


def _unreadable_source_error(real_source: Path, read_error: OSError) -> CommandError:
    return CommandError(f"cannot check {quote_untrusted_path(real_source)}: {read_error.strerror}")


def _check_real_source(real_source: Path, *, mount_flags: int) -> None:
    """Raises CommandError when another user can reach `real_source` on a mount with these flags.

    Raises OSError when a directory above `real_source` cannot be read.
    """
    if not _has_nosuid_and_nodev(mount_flags) and not _has_private_ancestor(real_source):
        raise CommandError(
            f"another user of the host can reach {quote_untrusted_path(real_source)}, and a program"
            " in the box can create a set-user-ID file or a device file in it. Mount its file"
            " system with nosuid and nodev, or remove the access of the group and of the others"
            " from a directory above it that belongs to you, for example with `chmod 700`"
        )


def check_writable_bind_source(source: Path) -> None:
    """Raises CommandError when a file in `source` can give root to another user of the host.

    This is the case when another user can reach `source` and the file
    system of `source` is not mounted with both nosuid and nodev. Also raises
    CommandError when `source` cannot be checked.
    """
    real_source = source.resolve()
    try:
        _check_real_source(real_source, mount_flags=os.statvfs(real_source).f_flag)
    except OSError as read_error:
        raise _unreadable_source_error(real_source, read_error) from None


def check_open_writable_bind_source(directory_fd: int) -> None:
    """Raises CommandError when a file in the open directory can give root to another user.

    The conditions are those of `check_writable_bind_source`, for the
    directory that `directory_fd` holds. The check reads the flags of the
    mount through the descriptor, so they are the flags of the open
    directory also when another user replaces its path after the open. The
    check reads the directories above through the path that the open
    directory has at the time of the check.
    """
    real_source = Path(os.readlink(f"/proc/self/fd/{directory_fd}"))
    try:
        _check_real_source(real_source, mount_flags=os.statvfs(directory_fd).f_flag)
    except OSError as read_error:
        raise _unreadable_source_error(real_source, read_error) from None
