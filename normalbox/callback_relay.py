"""Ports on which a program in the box waits for a callback from the browser."""

import socket
import struct
from pathlib import Path

from .errors import CommandError

# TODO: Relay a callback from the browser on the host to the box.

# The host must receive the callback on the same port as the box, because the
# program in the box gave that port to the page in the browser. An OAuth server
# also requires the same redirect URI when the program exchanges the code. The
# range is below the ephemeral ports of Linux (from 32768) and Windows (from
# 49152), so the port is rarely in use on the host.
CALLBACK_PORT_FIRST = 20000
CALLBACK_PORT_LAST = 29999

# The state of a socket that listens, in /proc/net/tcp (TCP_LISTEN in the
# source of Linux).
_LISTEN_STATE = "0A"


def _address_as_listed(family: socket.AddressFamily, address: str) -> str:
    """Returns `address` in the form that /proc/net/tcp and tcp6 show."""
    packed = socket.inet_pton(family, address)
    # The kernel prints each 32-bit word of the address as a hexadecimal
    # number in the byte order of the CPU.
    words = struct.unpack(f"={len(packed) // 4}I", packed)
    return "".join(f"{word:08X}" for word in words)


# The relay connects to 127.0.0.1 in the box. A socket on the IPv6 address
# `::` also accepts that connection, unless the program set IPV6_V6ONLY,
# which the table does not show. Node.js 26.13.1 bound `::` when `listen`
# had no host.
_REACHABLE_ADDRESSES = frozenset(
    {
        _address_as_listed(socket.AF_INET, "127.0.0.1"),
        _address_as_listed(socket.AF_INET, "0.0.0.0"),
        _address_as_listed(socket.AF_INET6, "::ffff:127.0.0.1"),
        _address_as_listed(socket.AF_INET6, "::"),
    }
)
_SOCKET_TABLE_NAMES = ("tcp", "tcp6")


def _table_has_listener(table: str, port: int) -> bool:
    """Returns whether `table` has a socket that the relay can reach on `port`.

    `table` is the text of /proc/net/tcp or tcp6.
    """
    # The first line holds the names of the columns.
    for line in table.splitlines()[1:]:
        _, local_address, _, state = line.split()[:4]
        address, _, listed_port = local_address.partition(":")
        if (
            state == _LISTEN_STATE
            and int(listed_port, 16) == port
            and address in _REACHABLE_ADDRESSES
        ):
            return True
    return False


def box_has_listener(box_pid: int, *, port: int) -> bool:
    """Returns whether a program in the box listens on `port` for 127.0.0.1.

    `box_pid` is the host PID of a process in the box. Returns False when the
    process does not exist.

    Raises CommandError when a table of the sockets cannot be read.
    """
    # The tables of /proc/<pid>/net list the sockets of the network namespace
    # of the process, so the host reads them without a command in the box.
    for name in _SOCKET_TABLE_NAMES:
        path = Path(f"/proc/{box_pid}/net/{name}")
        try:
            table = path.read_text()
        # A table does not exist when the process has ended, and tcp6 also
        # does not exist when the kernel has no IPv6.
        except FileNotFoundError:
            continue
        except OSError as read_error:
            raise CommandError(f"cannot read {path}: {read_error}") from None
        if _table_has_listener(table, port):
            return True
    return False
