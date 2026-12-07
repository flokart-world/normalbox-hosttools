"""Takes and checks the lock of a workspace.

The process that holds the lock owns the run of the workspace.
"""

import contextlib
import fcntl
import os
import struct
from collections.abc import Callable, Iterator

from .files import make_private_directory
from .workspace import Workspace

# struct flock of fcntl(2): l_type, l_whence, l_start, l_len and l_pid, in
# the native layout. On 64-bit Linux with Python 3.13, F_OFD_GETLK and
# F_OFD_SETLK accepted this layout.
_FLOCK_FORMAT = "hhqqi"
_LOCK_FILE_NAME = "lock"


def _pack_whole_file_lock(lock_type: int) -> bytes:
    # l_start 0 and l_len 0 cover the whole file, and an OFD lock must have
    # l_pid 0 (fcntl(2)).
    return struct.pack(_FLOCK_FORMAT, lock_type, os.SEEK_SET, 0, 0, 0)


@contextlib.contextmanager
def hold_lock(ws: Workspace) -> Iterator[bool]:
    """Takes the lock of `ws` for the `with` block, and yields whether it was taken.

    The lock is not taken when another process holds it.
    """
    make_private_directory(ws.runtime_dir)
    with open(ws.runtime_dir / _LOCK_FILE_NAME, "w") as lock_file:
        try:
            # An open file description lock stays with a forked child, and
            # can be queried without taking it.
            fcntl.fcntl(lock_file, fcntl.F_OFD_SETLK, _pack_whole_file_lock(fcntl.F_WRLCK))
        except (BlockingIOError, PermissionError):
            yield False
            return
        yield True


def run_as_owner(
    work: Callable[[], int], *, ws: Workspace, if_lock_taken_by_other: Callable[[], int]
) -> int:
    """Calls `work` while this process holds the lock of `ws`, and returns its status.

    Calls `if_lock_taken_by_other` in place of `work` when another process
    holds the lock, and returns the status that it returns.
    """
    with hold_lock(ws) as locked:
        if locked:
            return work()
    return if_lock_taken_by_other()


def lock_is_free(ws: Workspace) -> bool:
    """Returns whether no process holds the lock of `ws` at the time of the call.

    The check does not take the lock.
    """
    try:
        with open(ws.runtime_dir / _LOCK_FILE_NAME) as lock_file:
            holder = fcntl.fcntl(lock_file, fcntl.F_OFD_GETLK, _pack_whole_file_lock(fcntl.F_WRLCK))
    except FileNotFoundError:
        return True
    lock_type, *_ = struct.unpack(_FLOCK_FORMAT, holder)
    return lock_type == fcntl.F_UNLCK
