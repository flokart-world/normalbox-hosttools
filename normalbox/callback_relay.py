"""Ports on which a program in the box waits for a callback from the browser."""

import os
import socket
import struct

from .commands import capture_checked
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
_IPV6_TABLE_NAME = "tcp6"
_SOCKET_TABLE_NAMES = ("tcp", _IPV6_TABLE_NAME)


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


class BoxProcess:
    """A process in the box, which shows the sockets of the box to the host.

    The host holds the directory of the process in /proc open. The directory
    stays bound to the process, so the host never reads the directory of
    another process that later gets the same PID.
    """

    def __init__(self, *, pid: int, proc_dir_fd: int) -> None:
        self._pid = pid
        self._proc_dir_fd = proc_dir_fd

    @classmethod
    def open(cls, container_id: str, *, timeout_in_seconds: float) -> "BoxProcess":
        """Returns the main process of the container `container_id`.

        Raises CommandError when Docker fails or does not finish in
        `timeout_in_seconds` seconds, when the container does not run, or
        when its directory in /proc cannot be opened.
        """

        def inspect_pid() -> int:
            output = capture_checked(
                ["docker", "inspect", "--format", "{{.State.Pid}}", "--", container_id],
                timeout_in_seconds=timeout_in_seconds,
            )
            return int(output)

        pid = inspect_pid()
        # Docker gives the PID 0 for a container that does not run.
        if pid == 0:
            raise CommandError(f"the container {container_id} does not run")
        path = f"/proc/{pid}"
        try:
            proc_dir_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as open_error:
            raise CommandError(f"cannot open {path}: {open_error}") from None
        try:
            # The process can end between the 2 steps above, and another
            # process can get its PID. The container still has the PID after
            # the open only when the opened directory is of the container.
            if inspect_pid() != pid:
                raise CommandError(f"the container {container_id} stopped or restarted")
        except BaseException:
            os.close(proc_dir_fd)
            raise
        return cls(pid=pid, proc_dir_fd=proc_dir_fd)

    def close(self) -> None:
        os.close(self._proc_dir_fd)

    def __enter__(self) -> "BoxProcess":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _read_table(self, name: str) -> str:
        with open(
            f"net/{name}",
            opener=lambda path, flags: os.open(path, flags, dir_fd=self._proc_dir_fd),
        ) as table:
            return table.read()

    def has_listener(self, *, port: int) -> bool:
        """Returns whether a program in the box listens on `port` for 127.0.0.1.

        Returns False when the process has ended.

        Raises CommandError when a table of the sockets cannot be read.
        """
        # The tables in net/ of the process list the sockets of the network
        # namespace of the process, so the host reads them without a command
        # in the box.
        for name in _SOCKET_TABLE_NAMES:
            try:
                table = self._read_table(name)
            except ProcessLookupError:
                return False
            # tcp6 does not exist when the kernel has no IPv6.
            except FileNotFoundError:
                if name != _IPV6_TABLE_NAME:
                    raise CommandError(f"/proc/{self._pid}/net/{name} does not exist") from None
                continue
            except OSError as read_error:
                raise CommandError(
                    f"cannot read /proc/{self._pid}/net/{name}: {read_error}"
                ) from None
            if _table_has_listener(table, port):
                return True
        return False
