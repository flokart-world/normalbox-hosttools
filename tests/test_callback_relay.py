import errno
import io
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from normalbox import callback_relay
from normalbox.errors import CommandError

_HEADER = (
    "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
    "   uid  timeout inode\n"
)
# The addresses as a little-endian CPU lists them, such as x86-64.
_LOOPBACK = "0100007F"
_ANY = "00000000"
_BRIDGE = "020011AC"
_IPV6_ANY = "00000000000000000000000000000000"
_IPV6_MAPPED_LOOPBACK = "0000000000000000FFFF00000100007F"
_IPV6_LOOPBACK = "00000000000000000000000001000000"
# 4E20 is the port 20000, and 4E21 the port 20001.
_PORT = 20000
_LISTEN = "0A"
_ESTABLISHED = "01"


def _row(*, local_address: str, state: str) -> str:
    return (
        f"   0: {local_address} 00000000:0000 {state} 00000000:00000000"
        " 00:00000000 00000000  1000        0 12345 1 0000000000000000 100 0 0 10 0\n"
    )


def _open_directory(path):
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY)


_SITE = "https://sign-in.example"
_ORIGINS = frozenset({_SITE})


def _sign_in_url(*redirect_uris: str, site: str = _SITE) -> str:
    query = urlencode([("client_id", "box")] + [("redirect_uri", uri) for uri in redirect_uris])
    return f"{site}/authorize?{query}"


class FindCallbackPortTest(unittest.TestCase):
    def find(self, url):
        return callback_relay.find_callback_port(url, origins=_ORIGINS)

    def test_finds_the_port_of_a_callback(self):
        for host in ("localhost", "127.0.0.1", "LOCALHOST"):
            for scheme in ("http", "https"):
                with self.subTest(host=host, scheme=scheme):
                    url = _sign_in_url(f"{scheme}://{host}:20000/callback")
                    self.assertEqual(self.find(url), 20000)

    def test_accepts_the_ends_of_the_range(self):
        for port in (callback_relay.CALLBACK_PORT_FIRST, callback_relay.CALLBACK_PORT_LAST):
            with self.subTest(port=port):
                self.assertEqual(self.find(_sign_in_url(f"http://localhost:{port}/")), port)

    def test_ignores_a_port_outside_the_range(self):
        for port in (
            callback_relay.CALLBACK_PORT_FIRST - 1,
            callback_relay.CALLBACK_PORT_LAST + 1,
        ):
            with self.subTest(port=port):
                self.assertIsNone(self.find(_sign_in_url(f"http://localhost:{port}/")))

    def test_ignores_a_page_of_another_origin(self):
        for site in ("https://other.example", "http://sign-in.example"):
            with self.subTest(site=site):
                url = _sign_in_url("http://localhost:20000/callback", site=site)
                self.assertIsNone(self.find(url))

    def test_ignores_a_value_that_is_not_a_callback(self):
        for value in (
            "http://localhost/callback",
            "http://[::1]:20000/callback",
            "http://192.0.2.1:20000/callback",
            "ftp://localhost:20000/",
            "localhost:20000",
            "http://localhost:x/callback",
        ):
            with self.subTest(value=value):
                self.assertIsNone(self.find(_sign_in_url(value)))

    def test_ignores_different_ports(self):
        url = _sign_in_url("http://localhost:20000/", "http://localhost:20001/")
        self.assertIsNone(self.find(url))

    def test_accepts_the_same_port_twice(self):
        url = _sign_in_url("http://localhost:20000/", "http://127.0.0.1:20000/")
        self.assertEqual(self.find(url), 20000)


@unittest.skipUnless(sys.byteorder == "little", "the fixtures are of a little-endian CPU")
class HasListenerOnTablesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # The directory represents the directory of the process in /proc.
        self.proc_dir = Path(tmp.name)
        (self.proc_dir / "net").mkdir()

    def has_listener(self, **tables):
        """Returns the result for the tables of net/ in `tables`.

        A table that is not in `tables` does not exist.
        """
        for name, rows in tables.items():
            (self.proc_dir / "net" / name).write_text(_HEADER + rows)
        proc_dir_fd = _open_directory(self.proc_dir)
        with callback_relay.BoxProcess(
            container_id="box", pid=1234, proc_dir_fd=proc_dir_fd
        ) as process:
            return process.has_listener(port=_PORT)

    def test_finds_a_listener_on_the_loopback_address(self):
        self.assertTrue(
            self.has_listener(tcp=_row(local_address=f"{_LOOPBACK}:4E20", state=_LISTEN), tcp6="")
        )

    def test_finds_a_listener_on_all_addresses(self):
        self.assertTrue(self.has_listener(tcp=_row(local_address=f"{_ANY}:4E20", state=_LISTEN)))

    def test_finds_a_listener_on_all_ipv6_addresses(self):
        self.assertTrue(
            self.has_listener(tcp="", tcp6=_row(local_address=f"{_IPV6_ANY}:4E20", state=_LISTEN))
        )

    def test_finds_a_listener_on_the_mapped_loopback_address(self):
        self.assertTrue(
            self.has_listener(
                tcp="",
                tcp6=_row(local_address=f"{_IPV6_MAPPED_LOOPBACK}:4E20", state=_LISTEN),
            )
        )

    def test_ignores_a_listener_that_the_relay_cannot_reach(self):
        self.assertFalse(
            self.has_listener(
                tcp=_row(local_address=f"{_BRIDGE}:4E20", state=_LISTEN),
                tcp6=_row(local_address=f"{_IPV6_LOOPBACK}:4E20", state=_LISTEN),
            )
        )

    def test_ignores_a_connection_on_the_port(self):
        self.assertFalse(
            self.has_listener(tcp=_row(local_address=f"{_LOOPBACK}:4E20", state=_ESTABLISHED))
        )

    def test_ignores_a_listener_on_another_port(self):
        self.assertFalse(
            self.has_listener(tcp=_row(local_address=f"{_LOOPBACK}:4E21", state=_LISTEN))
        )

    def test_finds_a_listener_after_other_sockets(self):
        tcp = _row(local_address=f"{_LOOPBACK}:4E21", state=_LISTEN) + _row(
            local_address=f"{_LOOPBACK}:4E20", state=_LISTEN
        )
        self.assertTrue(self.has_listener(tcp=tcp))

    def test_reads_the_tcp_table_without_the_tcp6_table(self):
        self.assertTrue(
            self.has_listener(tcp=_row(local_address=f"{_LOOPBACK}:4E20", state=_LISTEN))
        )

    def test_reports_a_missing_tcp_table(self):
        with self.assertRaisesRegex(CommandError, "/proc/1234/net/tcp does not exist"):
            self.has_listener(tcp6="")

    def test_reports_a_table_that_cannot_be_read(self):
        (self.proc_dir / "net" / "tcp").mkdir()
        with self.assertRaisesRegex(CommandError, "cannot read /proc/1234/net/tcp: "):
            self.has_listener()


def _kernel_has_ipv6() -> bool:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::", 0))
    except OSError:
        return False
    return True


class HasListenerOnTheKernelTest(unittest.TestCase):
    def open_own_process(self):
        pid = os.getpid()
        return callback_relay.BoxProcess(
            container_id="box", pid=pid, proc_dir_fd=_open_directory(f"/proc/{pid}")
        )

    def assert_found_after_listen(self, server):
        port = server.getsockname()[1]
        with self.open_own_process() as process:
            self.assertFalse(process.has_listener(port=port))
            server.listen()
            self.assertTrue(process.has_listener(port=port))

    def test_finds_a_listener_on_the_loopback_address(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.bind(("127.0.0.1", 0))
            self.assert_found_after_listen(server)

    @unittest.skipUnless(_kernel_has_ipv6(), "the kernel has no IPv6")
    def test_finds_a_listener_on_all_ipv6_addresses(self):
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as server:
            server.bind(("::", 0))
            self.assert_found_after_listen(server)

    def test_finds_no_listener_after_the_process_ends(self):
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        proc_dir_fd = _open_directory(f"/proc/{child.pid}")
        with (
            socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server,
            callback_relay.BoxProcess(
                container_id="box", pid=child.pid, proc_dir_fd=proc_dir_fd
            ) as process,
        ):
            # The child shares the network namespace of the test.
            server.bind(("127.0.0.1", 0))
            server.listen()
            port = server.getsockname()[1]
            self.assertTrue(process.has_listener(port=port))
            child.kill()
            child.wait()
            self.assertFalse(process.has_listener(port=port))


class OpenBoxProcessTest(unittest.TestCase):
    def setUp(self):
        self.child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(self.child.wait)
        self.addCleanup(self.child.kill)

    def open_with_pids(self, *pids):
        """Opens the process of the container while Docker gives `pids`."""
        outputs = [f"{pid}\n" for pid in pids]
        with mock.patch.object(callback_relay, "capture_checked", side_effect=outputs) as capture:
            process = callback_relay.BoxProcess.open("c0ffee", timeout_in_seconds=30)
        self.addCleanup(process.close)
        return process, capture

    def test_opens_the_main_process_of_the_container(self):
        process, capture = self.open_with_pids(self.child.pid, self.child.pid)
        self.assertEqual(process.container_id, "c0ffee")
        inspect = mock.call(
            ["docker", "inspect", "--format", "{{.State.Pid}}", "--", "c0ffee"],
            timeout_in_seconds=30,
        )
        self.assertEqual(capture.call_args_list, [inspect, inspect])

    def test_refuses_a_container_that_does_not_run(self):
        with self.assertRaisesRegex(CommandError, "the container c0ffee does not run"):
            self.open_with_pids(0)

    def test_refuses_a_container_that_restarted_during_the_open(self):
        open_fds = os.listdir("/proc/self/fd")
        with self.assertRaisesRegex(CommandError, "the container c0ffee stopped or restarted"):
            self.open_with_pids(self.child.pid, self.child.pid + 1)
        # The directory of the process that the container no longer has is
        # closed.
        self.assertEqual(os.listdir("/proc/self/fd"), open_fds)

    def test_closes_the_directory_when_the_second_inspection_fails(self):
        open_fds = os.listdir("/proc/self/fd")
        outputs = [f"{self.child.pid}\n", CommandError("docker inspect failed")]
        with (
            mock.patch.object(callback_relay, "capture_checked", side_effect=outputs),
            self.assertRaisesRegex(CommandError, "docker inspect failed"),
        ):
            callback_relay.BoxProcess.open("c0ffee", timeout_in_seconds=30)
        self.assertEqual(os.listdir("/proc/self/fd"), open_fds)

    def test_reports_a_process_that_ended_before_the_open(self):
        self.child.kill()
        self.child.wait()
        with self.assertRaisesRegex(CommandError, f"cannot open /proc/{self.child.pid}: "):
            self.open_with_pids(self.child.pid)


_IMAGE = "nginx:alpine@sha256:0"
# docker run exits with this status when Docker itself fails.
_DOCKER_FAILED_STATUS = 125
_RECEIVE_SIZE = 65536
# Bounds each wait of a test for the threads of the relay.
_WAIT_IN_SECONDS = 10
# A test that replaces threading.Lock creates the real locks with this.
_REAL_LOCK = threading.Lock
# An image of Alpine Linux with BusyBox, as the sidecar requires.
_SIDECAR_TEST_IMAGE = "nginx:alpine"


class _FakeBox:
    """Represents a BoxProcess whose program listens while `listening` is set."""

    container_id = "c0ffee"

    def __init__(self):
        self.listening = threading.Event()
        self.listening.set()
        self.closed = threading.Event()

    def has_listener(self, *, port):
        return self.listening.is_set()

    def close(self):
        self.closed.set()


def _free_port():
    with socket.create_server(("127.0.0.1", 0)) as probe:
        return probe.getsockname()[1]


def _receive_all(connection):
    received = b""
    while data := connection.recv(_RECEIVE_SIZE):
        received += data
    return received


def _connect(test, port):
    """Returns a connection to `port` on the host, which `test` closes at its end."""
    connection = socket.create_connection(("127.0.0.1", port), timeout=_WAIT_IN_SECONDS)
    test.addCleanup(connection.close)
    return connection


class _ShortWriter:
    """Represents the input of a sidecar that takes 1 byte at each write."""

    def __init__(self):
        self.written = b""
        self.closed = False

    def write(self, data):
        self.written += bytes(data[:1])
        return 1

    def close(self):
        self.closed = True


class CopyTest(unittest.TestCase):
    def setUp(self):
        self.relay_side, self.browser = socket.socketpair()
        self.addCleanup(self.relay_side.close)
        self.addCleanup(self.browser.close)

    def test_writes_all_data_to_a_sidecar_that_takes_a_part(self):
        sidecar_input = _ShortWriter()
        self.browser.sendall(b"GET /callback HTTP/1.1\r\n\r\n")
        self.browser.shutdown(socket.SHUT_WR)
        callback_relay._copy_to_sidecar(self.relay_side, sidecar_input)
        self.assertEqual(sidecar_input.written, b"GET /callback HTTP/1.1\r\n\r\n")
        self.assertTrue(sidecar_input.closed)

    def test_stops_the_copy_to_a_sidecar_that_has_ended(self):
        sidecar_input = mock.Mock()
        sidecar_input.write.side_effect = BrokenPipeError
        self.browser.sendall(b"GET / HTTP/1.1\r\n\r\n")
        callback_relay._copy_to_sidecar(self.relay_side, sidecar_input)
        sidecar_input.close.assert_called_once()

    def test_reads_all_errors_and_keeps_the_first_ones(self):
        # The errors are longer than 1 read of the copy.
        first_errors = b"a" * 4096
        sidecar_errors = io.BytesIO(first_errors + b"b" * callback_relay._COPY_BUFFER_SIZE * 2)
        kept = bytearray()
        callback_relay._keep_errors(sidecar_errors, kept)
        self.assertEqual(kept, first_errors)
        self.assertEqual(sidecar_errors.read(), b"")

    def test_stops_the_copy_to_a_browser_that_has_closed(self):
        self.browser.close()
        # The output is longer than 1 read of the copy, so the copy has more
        # to read after the first write fails.
        sidecar_output = io.BytesIO(b"x" * callback_relay._COPY_BUFFER_SIZE * 2)
        callback_relay._copy_from_sidecar(sidecar_output, self.relay_side)
        self.assertLess(sidecar_output.tell(), len(sidecar_output.getvalue()))


class CallbackRelayTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(callback_relay, "_POLL_INTERVAL_IN_SECONDS", 0.01))
        self.box = _FakeBox()
        self.warnings = []
        self.closed_relays = []
        self.on_closed = self.closed_relays.append
        self.port = _free_port()

    def start_relay(self, sidecar_command):
        with mock.patch.object(
            callback_relay, "_build_sidecar_command", return_value=sidecar_command
        ):
            relay = callback_relay.CallbackRelay(
                self.box,
                image=_IMAGE,
                port=self.port,
                warn=self.warnings.append,
                on_closed=self.on_closed,
            )
        self.addCleanup(relay.close)
        return relay

    def connect(self):
        return _connect(self, self.port)

    def test_relays_a_connection_through_the_sidecar(self):
        # cat represents the sidecar, and the program in the box echoes the
        # request.
        relay = self.start_relay(["cat"])
        connection = self.connect()
        connection.sendall(b"GET /callback?code=1 HTTP/1.1\r\n\r\n")
        connection.shutdown(socket.SHUT_WR)
        self.assertEqual(_receive_all(connection), b"GET /callback?code=1 HTTP/1.1\r\n\r\n")
        relay.close()
        self.assertEqual(self.warnings, [])

    def test_closes_the_connection_when_the_sidecar_ends(self):
        # The test does not end its side of the connection.
        relay = self.start_relay(["sh", "-c", "echo response"])
        connection = self.connect()
        self.assertEqual(_receive_all(connection), b"response\n")
        relay.close()
        self.assertEqual(self.warnings, [])

    def test_closes_when_the_box_stops_listening(self):
        self.start_relay(["cat"])
        self.box.listening.clear()
        self.assertTrue(self.box.closed.wait(_WAIT_IN_SECONDS))
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", self.port), timeout=_WAIT_IN_SECONDS).close()

    def test_closes_when_the_check_of_the_box_fails_unexpectedly(self):
        self.box.has_listener = mock.Mock(side_effect=ValueError("a malformed table"))
        relay = self.start_relay(["cat"])
        self.assertTrue(self.box.closed.wait(_WAIT_IN_SECONDS))
        self.assertEqual(self.closed_relays, [relay])
        self.assertEqual(
            self.warnings,
            [f"the relay of port {self.port} stopped: ValueError('a malformed table')"],
        )
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", self.port), timeout=_WAIT_IN_SECONDS).close()

    def test_closes_the_box_when_the_last_close_fails(self):
        self.box.has_listener = mock.Mock(side_effect=ValueError("a malformed table"))
        self.on_closed = mock.Mock(side_effect=RuntimeError("on_closed failed"))
        thread_ended = threading.Event()
        with mock.patch.object(threading, "excepthook", side_effect=lambda _: thread_ended.set()):
            self.start_relay(["cat"])
            self.assertTrue(thread_ended.wait(_WAIT_IN_SECONDS))
        self.assertTrue(self.box.closed.is_set())

    def test_calls_on_closed_once_when_the_close_ends(self):
        relay = self.start_relay(["cat"])
        relay.close()
        relay.close()
        self.assertEqual(self.closed_relays, [relay])

    def test_calls_on_closed_when_the_relay_closes_itself(self):
        relay = self.start_relay(["cat"])
        self.box.listening.clear()
        self.assertTrue(self.box.closed.wait(_WAIT_IN_SECONDS))
        self.assertEqual(self.closed_relays, [relay])

    def test_closes_when_the_tables_of_the_box_cannot_be_read(self):
        self.box.has_listener = mock.Mock(side_effect=CommandError("cannot read the table"))
        self.start_relay(["cat"])
        self.assertTrue(self.box.closed.wait(_WAIT_IN_SECONDS))
        self.assertEqual(
            self.warnings, [f"the relay of port {self.port} stopped: cannot read the table"]
        )

    def test_closes_when_the_accept_fails(self):
        too_many_files = OSError(errno.EMFILE, "Too many open files")
        with mock.patch.object(socket.socket, "accept", side_effect=too_many_files):
            self.start_relay(["cat"])
            self.assertTrue(self.box.closed.wait(_WAIT_IN_SECONDS))
        self.assertEqual(
            self.warnings,
            [f"the relay of port {self.port} stopped: [Errno 24] Too many open files"],
        )

    def test_close_ends_the_sidecars(self):
        relay = self.start_relay(["sh", "-c", "echo running; exec sleep 60"])
        connection = self.connect()
        self.assertEqual(connection.recv(_RECEIVE_SIZE), b"running\n")
        relay.close()
        self.assertEqual(_receive_all(connection), b"")
        self.assertEqual(self.warnings, [])

    def test_close_stops_waiting_for_a_sidecar_that_does_not_end(self):
        self.enterContext(mock.patch.object(callback_relay, "_CLOSE_WAIT_IN_SECONDS", 0.1))
        ended = Path(self.enterContext(tempfile.TemporaryDirectory())) / "ended"
        # The sidecar ignores SIGTERM, and ends when the test creates the file.
        relay = self.start_relay(
            ["sh", "-c", f"trap '' TERM; echo running; until [ -e {ended} ]; do sleep 0.01; done"]
        )
        connection = self.connect()
        self.assertEqual(connection.recv(_RECEIVE_SIZE), b"running\n")
        relay.close()
        # The sidecar still runs, so the connection has not ended.
        connection.setblocking(False)
        with self.assertRaises(BlockingIOError):
            connection.recv(_RECEIVE_SIZE)
        connection.setblocking(True)
        ended.touch()
        self.assertEqual(_receive_all(connection), b"")

    def test_a_later_close_waits_for_the_first_close(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        terminated = directory / "terminated"
        ended = directory / "ended"
        # The sidecar records SIGTERM instead of ending, and ends when the
        # test creates the file `ended`.
        relay = self.start_relay(
            [
                "sh",
                "-c",
                f"trap 'touch {terminated}' TERM; echo running;"
                f" until [ -e {ended} ]; do sleep 0.01; done",
            ]
        )
        close_ended = relay._close_ended
        original_wait = close_ended.wait
        later_close_waits = threading.Event()
        ends_seen_by_the_later_close = []

        def wait_for_the_end(timeout=None):
            later_close_waits.set()
            result = original_wait(timeout)
            ends_seen_by_the_later_close.append(close_ended.is_set())
            return result

        connection = self.connect()
        self.assertEqual(connection.recv(_RECEIVE_SIZE), b"running\n")
        first_close = threading.Thread(target=relay.close)
        first_close.start()
        # The first close sends SIGTERM, and then waits for the connection.
        deadline = time.monotonic() + _WAIT_IN_SECONDS
        while not terminated.exists():
            self.assertLess(time.monotonic(), deadline, "the sidecar received no SIGTERM")
            time.sleep(0.01)
        with mock.patch.object(close_ended, "wait", wait_for_the_end):
            later_close = threading.Thread(target=relay.close)
            later_close.start()
            self.assertTrue(later_close_waits.wait(_WAIT_IN_SECONDS))
            # The first close has not ended, because the sidecar still runs.
            self.assertFalse(close_ended.is_set())
            ended.touch()
            later_close.join(_WAIT_IN_SECONDS)
        self.assertFalse(later_close.is_alive())
        # The wait of the later close returned after the first close ended.
        self.assertEqual(ends_seen_by_the_later_close, [True])
        first_close.join(_WAIT_IN_SECONDS)
        self.assertEqual(self.warnings, [])

    def test_gives_no_warning_for_the_tables_after_the_close(self):
        reading = threading.Event()
        relay_closed = threading.Event()

        def has_listener(*, port):
            reading.set()
            relay_closed.wait(_WAIT_IN_SECONDS)
            raise CommandError("the box has stopped")

        self.box.has_listener = has_listener
        relay = self.start_relay(["cat"])
        self.assertTrue(reading.wait(_WAIT_IN_SECONDS))
        relay.close()
        relay_closed.set()
        self.assertTrue(self.box.closed.wait(_WAIT_IN_SECONDS))
        self.assertEqual(self.warnings, [])

    def test_closes_a_connection_that_arrives_during_the_close(self):
        accepted, browser = socket.socketpair()
        self.addCleanup(browser.close)
        released = threading.Event()

        def accept(listener):
            released.wait(_WAIT_IN_SECONDS)
            return accepted, ("127.0.0.1", 0)

        with (
            mock.patch.object(socket.socket, "accept", accept),
            mock.patch.object(callback_relay.subprocess, "Popen") as popen,
        ):
            relay = self.start_relay(["cat"])
            relay.close()
            released.set()
            self.assertEqual(_receive_all(browser), b"")
        popen.assert_not_called()
        self.assertEqual(self.warnings, [])

    def test_starts_no_sidecar_after_the_close(self):
        relay = self.start_relay(["cat"])
        relay.close()
        accepted, browser = socket.socketpair()
        self.addCleanup(browser.close)
        with mock.patch.object(callback_relay.subprocess, "Popen") as popen:
            relay._forward_through_sidecar(accepted)
        popen.assert_not_called()
        self.assertEqual(_receive_all(browser), b"")

    def test_warns_with_the_errors_of_a_failed_sidecar(self):
        relay = self.start_relay(
            ["sh", "-c", f"echo 'Unable to find image' >&2; exit {_DOCKER_FAILED_STATUS}"]
        )
        connection = self.connect()
        self.assertEqual(_receive_all(connection), b"")
        relay.close()
        self.assertEqual(
            self.warnings,
            [
                f"the relay of port {self.port} exited with status {_DOCKER_FAILED_STATUS}:"
                " Unable to find image"
            ],
        )

    def test_warns_when_the_sidecar_cannot_start(self):
        self.start_relay(["/nonexistent/docker"])
        connection = self.connect()
        # The relay warns before it closes the connection.
        self.assertEqual(_receive_all(connection), b"")
        self.assertEqual(len(self.warnings), 1)
        self.assertTrue(
            self.warnings[0].startswith(f"cannot start the relay of port {self.port}: ")
        )

    def test_refuses_a_port_in_use_on_the_host(self):
        with (
            socket.create_server(("127.0.0.1", self.port)),
            self.assertRaises(OSError) as raised,
        ):
            self.start_relay(["cat"])
        self.assertEqual(raised.exception.errno, errno.EADDRINUSE)
        self.assertFalse(self.box.closed.is_set())


class _FakeRelay:
    """Records the arguments of a CallbackRelay in place of starting one."""

    def __init__(self, box, *, image, port, warn, on_closed):
        self.box = box
        self.image = image
        self.port = port
        self.closed = False
        self.during_close = lambda: None
        self._on_closed = on_closed
        self.close_calls = 0

    def report_closed(self):
        """Calls `on_closed` as the real relay does after its close."""
        self._on_closed(self)

    def close(self):
        self.close_calls += 1
        if self.closed:
            return
        self.during_close()
        self.closed = True
        self.report_closed()


class CallbackRelayRegistryTest(unittest.TestCase):
    def setUp(self):
        self.boxes = []
        self.started = []
        self.warnings = []

        self.earlier_relays_closed = []

        def start_relay(*args, **kwargs):
            relay = _FakeRelay(*args, **kwargs)
            # The real relay binds its port here.
            self.earlier_relays_closed.append(
                all(earlier.closed for earlier in self.started if earlier.port == relay.port)
            )
            self.started.append(relay)
            return relay

        self.enterContext(
            mock.patch.object(callback_relay, "CallbackRelay", side_effect=start_relay)
        )
        self.registry = self.make_registry(self.open_box)

    def make_registry(self, open_box):
        return callback_relay.CallbackRelayRegistry(
            origins=_ORIGINS, image=_IMAGE, open_box=open_box, warn=self.warnings.append
        )

    def open_box(self):
        box = _FakeBox()
        self.boxes.append(box)
        return box

    def open_box_without_listener(self):
        box = self.open_box()
        box.listening.clear()
        return box

    def start_relay_for_port(self, port, registry=None):
        url = _sign_in_url(f"http://localhost:{port}/callback")
        (registry or self.registry).start_relay_for(url)

    def test_starts_a_relay_for_a_callback(self):
        self.start_relay_for_port(20000)
        [relay] = self.started
        self.assertIs(relay.box, self.boxes[0])
        self.assertEqual((relay.image, relay.port), (_IMAGE, 20000))
        self.assertEqual(self.warnings, [])

    def test_ignores_a_link_of_another_origin(self):
        self.registry.start_relay_for("https://other.example/?redirect_uri=http://localhost:20000/")
        self.assertEqual(self.boxes, [])
        self.assertEqual(self.warnings, [])

    def test_warns_when_no_program_listens(self):
        self.start_relay_for_port(20000, self.make_registry(self.open_box_without_listener))
        self.assertEqual(self.started, [])
        self.assertTrue(self.boxes[0].closed.is_set())
        self.assertEqual(
            self.warnings,
            [
                "the callback on port 20000 is not relayed:"
                " no program in the box listens on port 20000"
            ],
        )

    def test_warns_when_the_box_cannot_be_opened(self):
        open_box = mock.Mock(side_effect=CommandError("the box does not run"))
        self.start_relay_for_port(20000, self.make_registry(open_box))
        self.assertEqual(
            self.warnings, ["the callback on port 20000 is not relayed: the box does not run"]
        )

    def test_warns_when_the_port_is_in_use(self):
        in_use = OSError(errno.EADDRINUSE, "Address already in use")
        with mock.patch.object(callback_relay, "CallbackRelay", side_effect=in_use):
            self.start_relay_for_port(20000)
        self.assertTrue(self.boxes[0].closed.is_set())
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("Address already in use", self.warnings[0])

    def test_replaces_the_relay_of_the_same_port(self):
        self.start_relay_for_port(20000)
        self.start_relay_for_port(20000)
        first, second = self.started
        self.assertTrue(first.closed)
        self.assertFalse(second.closed)
        self.assertIs(second.box, self.boxes[1])
        self.assertEqual(self.earlier_relays_closed, [True, True])

    def test_another_port_starts_while_a_relay_closes(self):
        self.start_relay_for_port(20000)
        other_start = threading.Thread(target=self.start_relay_for_port, args=(20001,))
        ended_during_close = []

        def start_other_port():
            other_start.start()
            other_start.join(_WAIT_IN_SECONDS)
            ended_during_close.append(not other_start.is_alive())

        self.started[0].during_close = start_other_port
        self.start_relay_for_port(20000)
        other_start.join()
        self.assertEqual(ended_during_close, [True])
        self.assertEqual([relay.port for relay in self.started], [20000, 20001, 20000])

    def test_keeps_the_relays_of_other_ports(self):
        self.start_relay_for_port(20000)
        self.start_relay_for_port(20001)
        self.assertEqual([relay.port for relay in self.started], [20000, 20001])
        self.assertFalse(any(relay.closed for relay in self.started))

    def test_close_closes_the_later_relays_when_a_close_raises(self):
        self.start_relay_for_port(20000)
        self.start_relay_for_port(20001)
        first, second = self.started
        first.during_close = mock.Mock(side_effect=RuntimeError("close failed"))
        second.during_close = mock.Mock(side_effect=RuntimeError("close failed"))
        with self.assertRaises(RuntimeError):
            self.registry.close()
        self.assertEqual((first.close_calls, second.close_calls), (1, 1))

    def test_close_closes_every_relay_and_stops_starting(self):
        self.start_relay_for_port(20000)
        self.start_relay_for_port(20001)
        self.registry.close()
        self.assertTrue(all(relay.closed for relay in self.started))
        self.start_relay_for_port(20002)
        self.assertEqual(len(self.boxes), 2)
        self.assertEqual(len(self.started), 2)

    def test_forgets_a_relay_that_closed_itself(self):
        self.start_relay_for_port(20000)
        [relay] = self.started
        relay.close()
        self.registry.close()
        self.assertEqual(relay.close_calls, 1)

    def test_a_late_close_keeps_the_new_relay_of_the_port(self):
        self.start_relay_for_port(20000)
        self.start_relay_for_port(20000)
        first, second = self.started
        first.report_closed()
        self.registry.close()
        self.assertTrue(second.closed)

    def test_forgets_a_relay_that_closes_while_it_starts(self):
        # The thread of a real relay can close it before the constructor
        # returns. The report of that close must wait until the relay enters
        # the registry. Nothing outside the registry can tell that the report
        # waits, except by a timed wait, so the test also checks the lock that
        # makes the report wait.
        locks = []

        def record_lock():
            lock = _REAL_LOCK()
            locks.append(lock)
            return lock

        with mock.patch.object(threading, "Lock", side_effect=record_lock):
            registry = self.make_registry(self.open_box)
        [registry_lock] = locks
        held_during_start = []
        reports = []

        def start_closing_relay(*args, **kwargs):
            held_during_start.append(registry_lock.locked())
            relay = _FakeRelay(*args, **kwargs)
            relay.closed = True
            report = threading.Thread(target=relay.report_closed)
            report.start()
            reports.append(report)
            self.started.append(relay)
            return relay

        with mock.patch.object(callback_relay, "CallbackRelay", side_effect=start_closing_relay):
            self.start_relay_for_port(20000, registry)
        reports[0].join()
        registry.close()
        self.assertEqual(held_during_start, [True])
        self.assertEqual(self.started[0].close_calls, 0)

    def test_close_during_a_start_closes_the_box(self):
        def open_box_and_close():
            box = self.open_box()
            self.registry.close()
            return box

        self.registry = self.make_registry(open_box_and_close)
        self.start_relay_for_port(20000)
        self.assertEqual(self.started, [])
        self.assertTrue(self.boxes[0].closed.is_set())
        self.assertEqual(self.warnings, [])


class BuildSidecarCommandTest(unittest.TestCase):
    def test_runs_in_the_network_of_the_box_without_privileges(self):
        command = callback_relay._build_sidecar_command(
            container_id="c0ffee", image=_IMAGE, port=20000
        )
        options = command[command.index("run") + 1 : command.index(_IMAGE)]
        for option in (
            ["--network", "container:c0ffee"],
            ["--cap-drop", "ALL"],
            ["--security-opt", "no-new-privileges"],
            ["--read-only"],
            ["--user", "65534:65534"],
            ["--log-driver", "none"],
        ):
            with self.subTest(option=option):
                start = options.index(option[0])
                self.assertEqual(options[start : start + len(option)], option)
        # The script reads the port as its first argument.
        self.assertEqual(command[-2:], ["sh", "20000"])


def _run_docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=True).stdout


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to run the sidecar with Docker and the network",
)
class SidecarOnDockerTest(unittest.TestCase):
    """Runs the real sidecar against nginx in a container that represents the box."""

    def setUp(self):
        self.port = _free_port()
        # nginx listens as the program in the box, on 127.0.0.1 and on the
        # port that the relay binds on the host. The pattern matches the
        # default.conf of nginx:alpine 1.31.10.
        listen = f"s/listen  *80;/listen 127.0.0.1:{self.port};/"
        self.container_id = _run_docker(
            "run",
            "-d",
            "--rm",
            _SIDECAR_TEST_IMAGE,
            "sh",
            "-c",
            f"sed -i '{listen}' /etc/nginx/conf.d/default.conf && exec nginx -g 'daemon off;'",
        ).strip()
        self.addCleanup(_run_docker, "rm", "-f", self.container_id)
        self.wait_until_nginx_answers()
        # Other containers of the image can run on the daemon.
        self.other_ids = set(self.running_ids())
        self.box = _FakeBox()
        self.box.container_id = self.container_id
        self.warnings = []
        self.relay = callback_relay.CallbackRelay(
            self.box,
            image=_SIDECAR_TEST_IMAGE,
            port=self.port,
            warn=self.warnings.append,
            on_closed=lambda relay: None,
        )
        self.addCleanup(self.relay.close)

    def wait_until_nginx_answers(self):
        probe = ["exec", self.container_id, "wget", "-q", "-O", "/dev/null"]
        url = f"http://127.0.0.1:{self.port}/"
        deadline = time.monotonic() + _WAIT_IN_SECONDS
        while True:
            try:
                _run_docker(*probe, url)
                return
            except subprocess.CalledProcessError:
                if time.monotonic() > deadline:
                    raise
            time.sleep(0.1)

    def running_ids(self):
        return _run_docker("ps", "-q", "--filter", f"ancestor={_SIDECAR_TEST_IMAGE}").split()

    def sidecar_ids(self):
        return [
            container_id
            for container_id in self.running_ids()
            if container_id not in self.other_ids
        ]

    def connect(self):
        return _connect(self, self.port)

    def receive_response(self, connection):
        """Returns the status line of the response, after its body has arrived."""
        received = b""
        while b"</html>" not in received:
            data = connection.recv(_RECEIVE_SIZE)
            self.assertNotEqual(data, b"", f"the connection ended after {received!r}")
            received += data
        return received.partition(b"\r\n")[0]

    def test_ends_the_connection_when_the_box_closes_it_first(self):
        connection = self.connect()
        # nginx 1.31.10 closed the connection first after it answered HTTP/1.0.
        connection.sendall(b"GET / HTTP/1.0\r\n\r\n")
        # The test does not end its side of the connection.
        received = _receive_all(connection)
        self.assertTrue(received.startswith(b"HTTP/1.1 200 OK"), received)
        self.assertEqual(self.warnings, [])

    def test_relays_2_requests_on_1_connection(self):
        # nginx 1.31.10 kept an HTTP/1.1 connection open after the response.
        connection = self.connect()
        for _ in range(2):
            connection.sendall(b"GET / HTTP/1.1\r\nHost: box\r\n\r\n")
            self.assertEqual(self.receive_response(connection), b"HTTP/1.1 200 OK")

    def test_close_ends_a_sidecar_with_an_open_connection(self):
        connection = self.connect()
        connection.sendall(b"GET / HTTP/1.1\r\nHost: box\r\n\r\n")
        self.assertEqual(self.receive_response(connection), b"HTTP/1.1 200 OK")
        self.assertEqual(len(self.sidecar_ids()), 1)
        self.relay.close()
        self.assertEqual(_receive_all(connection), b"")
        deadline = time.monotonic() + _WAIT_IN_SECONDS
        while self.sidecar_ids() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(self.sidecar_ids(), [])
        self.assertEqual(self.warnings, [])
