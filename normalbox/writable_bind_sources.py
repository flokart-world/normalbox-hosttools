"""Checks the paths of the host that the box mounts and can write."""

import os
import stat
from pathlib import Path

from .errors import CommandError
from .terminal_text import quote_untrusted_path

_GROUP_AND_OTHERS = stat.S_IRWXG | stat.S_IRWXO


def _is_mounted_with_nosuid_and_nodev(path: Path) -> bool:
    flags = os.statvfs(path).f_flag
    return bool(flags & os.ST_NOSUID) and bool(flags & os.ST_NODEV)


def _is_private(directory: Path) -> bool:
    status = directory.stat()
    return status.st_uid in (0, os.geteuid()) and not status.st_mode & _GROUP_AND_OTHERS


def _has_private_ancestor(path: Path) -> bool:
    return any(_is_private(ancestor) for ancestor in path.parents)


def check_writable_bind_source(source: Path) -> None:
    """Raises CommandError when a file in `source` can give root to another user of the host.

    This is the case when another user can reach `source` and the file
    system of `source` is not mounted with both nosuid and nodev. Also raises
    CommandError when `source` cannot be checked.
    """
    real_source = source.resolve()
    try:
        is_safe = _is_mounted_with_nosuid_and_nodev(real_source) or _has_private_ancestor(
            real_source
        )
    except OSError as read_error:
        raise CommandError(
            f"cannot check {quote_untrusted_path(real_source)}: {read_error.strerror}"
        ) from None
    if not is_safe:
        raise CommandError(
            f"another user of the host can reach {quote_untrusted_path(real_source)}, and a program"
            " in the box can create a set-user-ID file or a device file in it. Mount its file"
            " system with nosuid and nodev, or remove the access of the group and of the others"
            " from a directory above it that belongs to you, for example with `chmod 700`"
        )
