"""Reserves a host port for each workspace of the Unix user of the host."""

import errno
import fcntl
import socket
from pathlib import Path

from .errors import CommandError
from .files import write_atomically

PORT_FIRST = 47100
PORT_LAST = 47999
PORT_FILE_NAME = "port"
PORT_LOCK_FILE_NAME = "port.lock"
_PORT_FILE_MODE = 0o644


def _read_port(path: Path) -> int | None:
    """Returns the port in `path`, or None when the file does not exist.

    Raises CommandError when the file cannot be read or holds no valid port.
    """
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    except OSError as read_error:
        raise CommandError(f"cannot read {path}: {read_error}") from None
    except UnicodeDecodeError:
        # Bytes that are not UTF-8 hold no valid port either.
        text = ""
    stripped = text.strip()
    # str.isdigit alone accepts digits that int() rejects, such as '²'.
    valid = stripped.isascii() and stripped.isdigit()
    if not valid or not PORT_FIRST <= int(stripped) <= PORT_LAST:
        raise CommandError(
            f"{path} must hold a port in {PORT_FIRST}-{PORT_LAST}. "
            "Remove the file to reserve a new port."
        )
    return int(stripped)


def _ports_of_other_workspaces(*, base: Path, name: str) -> set[int]:
    used = set()
    for entry in base.iterdir():
        if entry.name == name or not entry.is_dir():
            continue
        other_port = _read_port(entry / PORT_FILE_NAME)
        if other_port is not None:
            used.add(other_port)
    return used


def _is_free(port: int) -> bool:
    """Returns whether `port` on the loopback address is free.

    Raises CommandError when the probe fails for another reason than a port
    in use.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError as bind_error:
            if bind_error.errno == errno.EADDRINUSE:
                return False
            raise CommandError(f"cannot probe port {port}: {bind_error}") from None
    return True


def reserve_port(*, hosttools_state_dir: Path, name: str) -> int:
    """Returns the port of workspace `name`, and reserves it on first use.

    `hosttools_state_dir` holds 1 state directory for each workspace, and must
    exist.

    Raises CommandError when a port file cannot be read or is invalid, when
    the probe of a port fails, or when no port is free.
    """
    path = hosttools_state_dir / name / PORT_FILE_NAME
    # 2 workspaces can start at the same time, so the reservation holds a lock
    # that all workspaces of the Unix user of the host share.
    with open(hosttools_state_dir / PORT_LOCK_FILE_NAME, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stored_port = _read_port(path)
        if stored_port is not None:
            return stored_port
        used = _ports_of_other_workspaces(base=hosttools_state_dir, name=name)
        for candidate in range(PORT_FIRST, PORT_LAST + 1):
            if candidate not in used and _is_free(candidate):
                path.parent.mkdir(exist_ok=True)
                write_atomically(f"{candidate}\n", path=path, mode=_PORT_FILE_MODE)
                return candidate
    raise CommandError(f"no free port in {PORT_FIRST}-{PORT_LAST}")
