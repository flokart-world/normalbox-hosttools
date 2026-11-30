"""Relays a callback from the browser on the host to a program in the box."""

import contextlib
import os
import socket
import struct
import subprocess
import threading
import time
from collections.abc import Callable, Set
from typing import BinaryIO
from urllib.parse import parse_qsl, urlsplit

from .commands import capture_checked
from .errors import CommandError
from .origins import extract_https_origin

# The host must receive the callback on the same port as the box, because the
# program in the box gave that port to the page in the browser. An OAuth server
# also requires the same redirect URI when the program exchanges the code. The
# range is below the ephemeral ports of Linux (from 32768) and Windows (from
# 49152), so the port is rarely in use on the host.
CALLBACK_PORT_FIRST = 20000
CALLBACK_PORT_LAST = 29999

_CALLBACK_SCHEMES = frozenset({"http", "https"})
# The relay listens on 127.0.0.1 of the host, so the browser reaches it only
# through these hosts.
_CALLBACK_HOSTS = frozenset({"localhost", "127.0.0.1"})


def _parse_callback_port(value: str) -> int | None:
    """Returns the port of `value` when `value` is the URL of a callback, and None otherwise."""
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in _CALLBACK_SCHEMES or parts.hostname not in _CALLBACK_HOSTS:
        return None
    if port is None or not CALLBACK_PORT_FIRST <= port <= CALLBACK_PORT_LAST:
        return None
    return port


def find_callback_port(url: str, *, origins: Set[str]) -> int | None:
    """Returns the port of the callback that `url` asks for, or None when it asks for none.

    `url` asks for a callback when its origin is in `origins`, and the values
    in its query hold URLs of a callback on 1 port. An origin in `origins`
    must have the form that extract_https_origin returns.
    """
    if extract_https_origin(url) not in origins:
        return None
    ports = {
        port
        for _, value in parse_qsl(urlsplit(url).query)
        if (port := _parse_callback_port(value)) is not None
    }
    # The page sends the browser to only 1 of the ports, and nothing tells
    # which one.
    return ports.pop() if len(ports) == 1 else None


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

    def __init__(self, *, container_id: str, pid: int, proc_dir_fd: int) -> None:
        self.container_id = container_id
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
        return cls(container_id=container_id, pid=pid, proc_dir_fd=proc_dir_fd)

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


_POLL_INTERVAL_IN_SECONDS = 2
_COPY_BUFFER_SIZE = 65536
_KEPT_ERROR_SIZE = 4096
# normalbox exits after close() even when the docker client of a sidecar does
# not end.
_CLOSE_WAIT_IN_SECONDS = 10
# The user and the group nobody of Alpine Linux, on which the image is based.
_NOBODY = "65534:65534"
_SIDECAR_SCRIPT = (
    # nc runs the shell of -e with the connection as the input and the output
    # of the shell. So the shell saves the input and the output of the sidecar
    # as fd 7 and 8 before nc starts. The fds are above 3, because nc 1.37.0
    # closed fd 3.
    "exec 7<&0 8>&1; "
    # XXX: BusyBox nc 1.37.0 continued to run after the program in the box
    # closed the connection, until the input of nc ended. A browser would then
    # wait for the end of a response that ends with the connection. The shell
    # of -e ends when the copy from the box ends, and the sidecar ends with
    # it.
    'exec nc 127.0.0.1 "$1" -e sh -c '
    # XXX: BusyBox cat 1.37.0 held the data from the connection until the
    # connection ended, so tee copies the data.
    '"tee <&7 8>&- & tee >&8"'
)


def _build_sidecar_command(*, container_id: str, image: str, port: int) -> list[str]:
    """Returns the command that connects its input and output to `port` in the container."""
    return [
        "docker",
        "run",
        "-i",
        "--rm",
        # The output of the sidecar can carry the code of the callback.
        "--log-driver",
        "none",
        # The shell is PID 1 without --init, and the kernel does not deliver
        # to it a signal that it does not handle. close() ends a sidecar with
        # SIGTERM.
        "--init",
        "--network",
        f"container:{container_id}",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--user",
        _NOBODY,
        image,
        "sh",
        "-c",
        _SIDECAR_SCRIPT,
        "sh",
        str(port),
    ]


def _copy_to_sidecar(connection: socket.socket, sidecar_input: BinaryIO) -> None:
    try:
        while data := connection.recv(_COPY_BUFFER_SIZE):
            # The input is not buffered, and such a write can write a part of
            # the data.
            unwritten = memoryview(data)
            while unwritten:
                unwritten = unwritten[sidecar_input.write(unwritten) :]
    # The sidecar has ended, or the connection was reset.
    except OSError:
        pass
    finally:
        # FIXME: When the browser closes the connection first, the end does
        # not reach the box, and the sidecar runs until the program in the box
        # closes the connection. The relay closes and ends the sidecar at the
        # latest when the program stops listening.
        with contextlib.suppress(OSError):
            sidecar_input.close()


def _keep_errors(sidecar_errors: BinaryIO, kept: bytearray) -> None:
    """Reads `sidecar_errors` to its end, and keeps the first bytes in `kept`."""
    # The sidecar would wait to write an error when nothing reads the pipe.
    while data := sidecar_errors.read(_COPY_BUFFER_SIZE):
        kept += data[: _KEPT_ERROR_SIZE - len(kept)]


def _copy_from_sidecar(sidecar_output: BinaryIO, connection: socket.socket) -> None:
    try:
        while data := sidecar_output.read(_COPY_BUFFER_SIZE):
            connection.sendall(data)
    # The browser closed the connection.
    except OSError:
        pass


class CallbackRelay:
    """Relays each connection to a port on the host to the same port in the box.

    The relay listens on 127.0.0.1 of the host. For each connection, it runs
    a sidecar container in the network namespace of the box, which connects
    to 127.0.0.1 in the box. The relay closes itself when no program in the
    box listens on the port.
    """

    def __init__(
        self,
        box: BoxProcess,
        *,
        image: str,
        port: int,
        warn: Callable[[str], None],
        on_closed: Callable[["CallbackRelay"], None],
    ) -> None:
        """Starts relaying.

        `image` must be an image of Alpine Linux with BusyBox. The relay owns
        `box` after this returns. The relay calls `on_closed` with itself
        once, when the first close() ends, in the thread that closes the
        relay.

        Raises OSError when the port cannot be bound on the host.
        """
        self._listener = socket.create_server(("127.0.0.1", port))
        self._box = box
        self._port = port
        self._sidecar_command = _build_sidecar_command(
            container_id=box.container_id, image=image, port=port
        )
        self._warn = warn
        self._on_closed = on_closed
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._close_ended = threading.Event()
        self._sidecars: set[subprocess.Popen] = set()
        self._sidecars_ended_by_close: set[subprocess.Popen] = set()
        self._forwarders: set[threading.Thread] = set()
        # The threads are daemons, so that normalbox can exit while a thread
        # waits for the browser.
        threading.Thread(target=self._accept_until_closed, daemon=True).start()
        threading.Thread(target=self._close_when_unused, daemon=True).start()

    def close(self) -> None:
        """Stops accepting connections, and ends the sidecars.

        Waits until each connection has ended, for at most
        _CLOSE_WAIT_IN_SECONDS. A later call waits for the same end. A sidecar
        that this ends gives no warning.
        """
        with self._lock:
            first_call = not self._closing.is_set()
            if first_call:
                self._closing.set()
                # A sidecar that has ended by itself still warns of its
                # status.
                sidecars = [sidecar for sidecar in self._sidecars if sidecar.poll() is None]
                self._sidecars_ended_by_close.update(sidecars)
                forwarders = list(self._forwarders)
        if not first_call:
            self._close_ended.wait()
            return
        try:
            # On Linux, a close alone does not wake a thread that waits in
            # accept, but a shutdown does.
            with contextlib.suppress(OSError):
                self._listener.shutdown(socket.SHUT_RDWR)
            self._listener.close()
            # The docker client of Docker 29.10.1 sent its SIGTERM to the
            # sidecar, and the sidecar ended and was removed.
            for sidecar in sidecars:
                sidecar.terminate()
            deadline = time.monotonic() + _CLOSE_WAIT_IN_SECONDS
            for forwarder in forwarders:
                forwarder.join(max(0, deadline - time.monotonic()))
        finally:
            self._close_ended.set()
            self._on_closed(self)

    def _warn_stopped(self, reason: object) -> None:
        self._warn(f"the relay of port {self._port} stopped: {reason}")

    def _start_sidecar(self) -> subprocess.Popen | None:
        """Returns a sidecar that runs, or None when the relay is closing.

        Raises OSError when the sidecar cannot start.
        """
        with self._lock:
            # close() ends only the sidecars that are in the set.
            if self._closing.is_set():
                return None
            sidecar = subprocess.Popen(
                self._sidecar_command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                # Ctrl+C in the terminal of normalbox reaches only normalbox,
                # and close() ends the sidecar.
                start_new_session=True,
            )
            self._sidecars.add(sidecar)
        return sidecar

    def _forward_through_sidecar(self, connection: socket.socket) -> None:
        with connection:
            try:
                sidecar = self._start_sidecar()
            except OSError as start_error:
                self._warn(f"cannot start the relay of port {self._port}: {start_error}")
                return
            if sidecar is None:
                return
            errors = bytearray()
            try:
                with sidecar:
                    upload = threading.Thread(
                        target=_copy_to_sidecar, args=(connection, sidecar.stdin), daemon=True
                    )
                    error_reader = threading.Thread(
                        target=_keep_errors, args=(sidecar.stderr, errors), daemon=True
                    )
                    upload.start()
                    error_reader.start()
                    _copy_from_sidecar(sidecar.stdout, connection)
                    # A close alone does not wake the thread that waits in
                    # recv.
                    with contextlib.suppress(OSError):
                        connection.shutdown(socket.SHUT_RDWR)
                    upload.join()
                    error_reader.join()
            finally:
                with self._lock:
                    self._sidecars.discard(sidecar)
                    ended_by_close = sidecar in self._sidecars_ended_by_close
            if sidecar.returncode != 0 and not ended_by_close:
                details = errors.decode(errors="replace").strip()
                self._warn(
                    f"the relay of port {self._port} exited with status {sidecar.returncode}"
                    + (f": {details}" if details else "")
                )

    def _run_forwarder(self, connection: socket.socket) -> None:
        try:
            self._forward_through_sidecar(connection)
        finally:
            with self._lock:
                self._forwarders.discard(threading.current_thread())

    def _accept_until_closed(self) -> None:
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError as accept_error:
                if not self._closing.is_set():
                    self._warn_stopped(accept_error)
                    self.close()
                return
            forwarder = threading.Thread(
                target=self._run_forwarder, args=(connection,), daemon=True
            )
            with self._lock:
                # close() waits only for the threads that are in the set.
                if self._closing.is_set():
                    connection.close()
                    return
                # The thread is started before it enters the set, because
                # close() cannot wait for a thread that has not started. The
                # thread leaves the set under the same lock, so it leaves the
                # set after it enters.
                forwarder.start()
                self._forwarders.add(forwarder)

    def _close_when_unused(self) -> None:
        try:
            while not self._closing.wait(_POLL_INTERVAL_IN_SECONDS):
                try:
                    listening = self._box.has_listener(port=self._port)
                except CommandError as read_error:
                    # The tables cannot be read after close() when the box
                    # stops at the same time.
                    if not self._closing.is_set():
                        self._warn_stopped(read_error)
                    listening = False
                if not listening:
                    self.close()
        # This thread is the only place that can report its own failure.
        except Exception as unexpected_error:
            # The repr names the type of the error, but the message of an
            # unexpected error may not name its type.
            self._warn_stopped(repr(unexpected_error))
        finally:
            # Only this thread notices that the box stopped listening. When an
            # error ends it, nothing else closes the relay, so the relay
            # closes here.
            try:
                self.close()
            finally:
                # Only this thread reads the tables of the box, so it closes
                # the box after the last read.
                self._box.close()


class CallbackRelayRegistry:
    """Starts the relays of the callbacks that links ask for, and keeps 1 relay for each port."""

    def __init__(
        self,
        *,
        origins: Set[str],
        image: str,
        open_box: Callable[[], BoxProcess],
        warn: Callable[[str], None],
    ) -> None:
        """Creates a registry that has no relay.

        `open_box` must return the main process of the box, or raise
        CommandError.
        """
        self._origins = origins
        self._image = image
        self._open_box = open_box
        self._warn = warn
        self._lock = threading.Lock()
        self._closed = False
        self._relays: dict[int, CallbackRelay] = {}

    def _forget(self, port: int, relay: CallbackRelay) -> None:
        with self._lock:
            # A new relay of the port can replace the closed relay before the
            # closed relay reports its close.
            if self._relays.get(port) is relay:
                del self._relays[port]

    def _replace_relay(self, port: int) -> None:
        with self._lock:
            if self._closed:
                return
            previous = self._relays.pop(port, None)
        # A close can wait for the connections of the relay, so it runs
        # without the lock. The previous relay holds the port on the host
        # until it closes, so the close ends before the new relay binds.
        if previous is not None:
            previous.close()
        box = self._open_box()
        try:
            if not box.has_listener(port=port):
                raise CommandError(f"no program in the box listens on port {port}")
            with self._lock:
                if self._closed:
                    box.close()
                    return
                # A relay that closes during this call waits for the lock in
                # on_closed, so it is forgotten after it enters the dict.
                self._relays[port] = CallbackRelay(
                    box,
                    image=self._image,
                    port=port,
                    warn=self._warn,
                    on_closed=lambda closed: self._forget(port, closed),
                )
        except BaseException:
            box.close()
            raise

    def start_relay_for(self, url: str) -> None:
        """Starts the relay of the callback that `url` asks for, if `url` asks for one.

        Replaces the relay of the same port. Warns when the relay cannot
        start, such as when the port is in use on the host.
        """
        port = find_callback_port(url, origins=self._origins)
        if port is None:
            return
        try:
            self._replace_relay(port)
        except (CommandError, OSError) as start_error:
            self._warn(f"the callback on port {port} is not relayed: {start_error}")

    def close(self) -> None:
        """Closes the relays, and starts no relay after this."""
        with self._lock:
            self._closed = True
            relays = list(self._relays.values())
            self._relays.clear()
        # A close that raises must not leave the later relays open, because
        # they are no longer in the dict.
        with contextlib.ExitStack() as closes:
            for relay in relays:
                closes.callback(relay.close)
