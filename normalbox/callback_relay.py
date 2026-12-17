import contextlib
import os
import re
import socket
import struct
import threading
from collections.abc import Callable, Set
from urllib.parse import parse_qsl, urlsplit

from . import sidecar_containers, sidecar_relay
from .docker_client import DockerClient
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
# A value that holds a control character or a space is not a URL. urlsplit of
# CPython 3.13.5 reads such a value as a URL, because it removes a control
# character and a space at the start of the value, and a tab and a line break
# at any place.
#
# A browser ends the authority of an http or https URL at "\" (WHATWG, "URL",
# "authority state"), and urlsplit does not. So the browser can go to a host
# other than the host that urlsplit gives.
_REFUSED_CALLBACK_CHARACTER_PATTERN = re.compile(r"[\x00-\x20\x7f\\]")


def _parse_callback_port(value: str) -> int | None:
    if _REFUSED_CALLBACK_CHARACTER_PATTERN.search(value):
        return None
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


def find_callback_port(*, url: str, origins: Set[str]) -> int | None:
    """Returns the port of the callback that `url` asks for, or None when it asks for none.

    An origin in `origins` must have the form that extract_https_origin returns.
    """
    if extract_https_origin(url) not in origins:
        return None
    ports = {
        port
        for _, value in parse_qsl(urlsplit(url).query)
        if (port := _parse_callback_port(value)) is not None
    }
    # The page sends the browser to only one of the ports, and nothing tells
    # which one.
    return ports.pop() if len(ports) == 1 else None


# The state of a socket that listens, in /proc/net/tcp (TCP_LISTEN in the
# source of Linux).
_LISTEN_STATE = "0A"


def _address_as_listed(*, family: socket.AddressFamily, address: str) -> str:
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
        _address_as_listed(family=socket.AF_INET, address="127.0.0.1"),
        _address_as_listed(family=socket.AF_INET, address="0.0.0.0"),
        _address_as_listed(family=socket.AF_INET6, address="::ffff:127.0.0.1"),
        _address_as_listed(family=socket.AF_INET6, address="::"),
    }
)
_IPV6_TABLE_NAME = "tcp6"
_SOCKET_TABLE_NAMES = ("tcp", _IPV6_TABLE_NAME)


def _table_has_listener(*, table: str, port: int) -> bool:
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
    def open(
        cls, container_id: str, *, docker_client: DockerClient, timeout_in_seconds: float
    ) -> "BoxProcess":
        def inspect_pid() -> int:
            output = docker_client.capture(
                ["inspect", "--format", "{{.State.Pid}}", "--", container_id],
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
            if _table_has_listener(table=table, port=port):
                return True
        return False


_POLL_INTERVAL_IN_SECONDS = 2


def _build_sidecar_arguments(*, box_id: str, project: str, image: str, port: int) -> list[str]:
    # Defaults --sig-proxy to true, because the client must forward the
    # incoming signals to the sidecar, in order to make
    # `SidecarRelay.release()` finish waiting before its timeout.
    return [
        "run",
        "-i",
        "--rm",
        *sidecar_containers.build_sidecar_options(box_id=box_id, project=project),
        image,
        *sidecar_relay.build_connect_command(port=port),
    ]


class CallbackRelay:
    def close(self) -> None:
        """Stops accepting connections, and ends the sidecars.

        Waits until each connection has ended, but stops waiting after a fixed
        time, so that normalbox can exit. A later call waits for the same end.
        A sidecar that this ends gives no warning.
        """
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._sidecar_relay.release().close()
            finally:
                self._on_closed(self)

    def _close_when_unused(self) -> None:
        try:
            while not self._sidecar_relay.wait_until_stopped(_POLL_INTERVAL_IN_SECONDS):
                try:
                    listening = self._box.has_listener(port=self._port)
                except CommandError as read_error:
                    # The tables cannot be read after close() when the box
                    # stops at the same time.
                    if not self._sidecar_relay.is_stopped():
                        self._sidecar_relay.warn_stopped(read_error)
                    listening = False
                if not listening:
                    self.close()
        # This thread is the only place that can report its own failure.
        except Exception as unexpected_error:
            # The repr names the type of the error, but the message of an
            # unexpected error may not name its type.
            self._sidecar_relay.warn_stopped(repr(unexpected_error))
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

    def __init__(
        self,
        *,
        box: BoxProcess,
        image: str,
        project: str,
        port: int,
        docker_client: DockerClient,
        warn: Callable[[str], None],
        on_closed: Callable[["CallbackRelay"], None],
    ) -> None:
        """Starts relaying.

        `image` must be an image that has ncat in its path. `project` is the
        Compose project of the box. `docker_client` runs the sidecars. The
        relay owns `box` after this returns.
        The relay calls `on_closed` with itself once, when the first close()
        ends, in the thread that closes the relay.

        Raises OSError when the port cannot be bound on the host, or when the
        thread that watches the box cannot start.
        """
        self._box = box
        self._port = port
        self._on_closed = on_closed
        self._close_lock = threading.Lock()
        self._closed = False
        self._sidecar_relay = sidecar_relay.SidecarRelay(
            host_port=sidecar_relay.ListeningPort(port),
            docker_client=docker_client,
            sidecar_arguments=_build_sidecar_arguments(
                box_id=box.container_id, project=project, image=image, port=port
            ),
            name=f"the relay of port {port}",
            warn=warn,
        )
        # The thread is a daemon, so that normalbox can exit while it waits.
        try:
            threading.Thread(target=self._close_when_unused, daemon=True).start()
        except RuntimeError as start_error:
            self._sidecar_relay.release().close()
            raise OSError(
                f"cannot start the thread of the relay of port {port}: {start_error}"
            ) from start_error


class CallbackRelayRegistry:
    def __init__(
        self,
        *,
        origins: Set[str],
        image: str,
        project: str,
        open_box: Callable[[], BoxProcess],
        docker_client: DockerClient,
        warn: Callable[[str], None],
    ) -> None:
        """Creates a registry that has no relay.

        `project` is the Compose project of the box. `open_box` must return
        the main process of the box, or raise CommandError. `docker_client`
        runs the sidecars.
        """
        self._origins = origins
        self._image = image
        self._project = project
        self._open_box = open_box
        self._docker_client = docker_client
        self._warn = warn
        self._lock = threading.Lock()
        self._closed = False
        self._relays: dict[int, CallbackRelay] = {}

    def _forget(self, relay: CallbackRelay, *, port: int) -> None:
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
                    box=box,
                    image=self._image,
                    project=self._project,
                    port=port,
                    docker_client=self._docker_client,
                    warn=self._warn,
                    on_closed=lambda closed: self._forget(closed, port=port),
                )
        except BaseException:
            box.close()
            raise

    def start_relay_for(self, url: str) -> None:
        port = find_callback_port(url=url, origins=self._origins)
        if port is None:
            return
        try:
            self._replace_relay(port)
        except (CommandError, OSError) as start_error:
            self._warn(f"the callback on port {port} is not relayed: {start_error}")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            relays = list(self._relays.values())
            self._relays.clear()
        # A close that raises must not leave the later relays open, because
        # they are no longer in the dict.
        with contextlib.ExitStack() as closes:
            for relay in relays:
                closes.callback(relay.close)
