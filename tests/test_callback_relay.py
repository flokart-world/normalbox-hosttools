import errno
import os
import shlex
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

from normalbox import callback_relay, sidecar_image
from normalbox.docker_client import DockerClient, prepare_docker_client
from normalbox.errors import CommandError
from tests.connections import (
    RECEIVE_SIZE,
    WAIT_IN_SECONDS,
    free_port,
    free_ports,
    open_connection,
    receive_all,
)
from tests.docker_client_fixtures import TEST_DOCKER_CLIENT
from tests.fake_docker import create_fake_docker_client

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
        return callback_relay.find_callback_port(url=url, origins=_ORIGINS)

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

    def test_ignores_a_value_with_a_control_character_a_space_or_a_backslash(self):
        for value in (
            " http://localhost:20000/",
            "\x01http://localhost:20000/",
            "ht\ntp://localhost:20000/",
            "http://local\thost:20000/",
            "http://localhost:2\r0000/",
            "http://localhost:20000/a b",
            "http://localhost:20000/\x7f",
            "http://other.example\\@localhost:20000/",
        ):
            with self.subTest(value=value):
                self.assertIsNone(self.find(_sign_in_url(value)))

    def test_finds_the_port_of_a_callback_with_a_userinfo_a_query_and_a_fragment(self):
        url = _sign_in_url("http://user:word@localhost:20000/callback?a=b%20c#d")
        self.assertEqual(self.find(url), 20000)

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
        self.proc_dir = Path(tmp.name)
        (self.proc_dir / "net").mkdir()

    def has_listener(self, **tables):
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
        docker_client = mock.Mock(spec=DockerClient)
        docker_client.capture.side_effect = [f"{pid}\n" for pid in pids]
        process = callback_relay.BoxProcess.open(
            "c0ffee", docker_client=docker_client, timeout_in_seconds=30
        )
        self.addCleanup(process.close)
        return process, docker_client.capture

    def test_opens_the_main_process_of_the_container(self):
        process, capture = self.open_with_pids(self.child.pid, self.child.pid)
        self.assertEqual(process.container_id, "c0ffee")
        inspect = mock.call(
            ["inspect", "--format", "{{.State.Pid}}", "--", "c0ffee"],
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
        self.assertEqual(os.listdir("/proc/self/fd"), open_fds)

    def test_closes_the_directory_when_the_second_inspection_fails(self):
        open_fds = os.listdir("/proc/self/fd")
        docker_client = mock.Mock(spec=DockerClient)
        docker_client.capture.side_effect = [
            f"{self.child.pid}\n",
            CommandError("docker inspect failed"),
        ]
        with self.assertRaisesRegex(CommandError, "docker inspect failed"):
            callback_relay.BoxProcess.open(
                "c0ffee", docker_client=docker_client, timeout_in_seconds=30
            )
        self.assertEqual(os.listdir("/proc/self/fd"), open_fds)

    def test_reports_a_process_that_ended_before_the_open(self):
        self.child.kill()
        self.child.wait()
        with self.assertRaisesRegex(CommandError, f"cannot open /proc/{self.child.pid}: "):
            self.open_with_pids(self.child.pid)


_IMAGE = "sha256:" + "0" * 64
_PROJECT = "normalbox-test"
# A test that replaces threading.Lock creates the real locks with this.
_REAL_LOCK = threading.Lock
# Represents the box. It has nginx and nc of BusyBox.
_BOX_TEST_IMAGE = "nginx:alpine"


class _FakeBox:
    container_id = "c0ffee"

    def __init__(self):
        self.listening = threading.Event()
        self.listening.set()
        self.closed = threading.Event()

    def has_listener(self, *, port):
        return self.listening.is_set()

    def close(self):
        self.closed.set()


class CallbackRelayTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(callback_relay, "_POLL_INTERVAL_IN_SECONDS", 0.01))
        self.box = _FakeBox()
        self.warnings = []
        self.closed_relays = []
        self.on_closed = self.closed_relays.append
        self.port = free_port()

    def start_relay(self, sidecar_command):
        relay = callback_relay.CallbackRelay(
            box=self.box,
            image=_IMAGE,
            project=_PROJECT,
            port=self.port,
            docker_client=create_fake_docker_client(
                self, script=f"exec {shlex.join(sidecar_command)}"
            ),
            warn=self.warnings.append,
            on_closed=self.on_closed,
        )
        self.addCleanup(relay.close)
        return relay

    def connect(self):
        return open_connection(test=self, port=self.port)

    def test_relays_a_connection_through_the_sidecar(self):
        relay = self.start_relay(["cat"])
        connection = self.connect()
        connection.sendall(b"GET /callback?code=1 HTTP/1.1\r\n\r\n")
        connection.shutdown(socket.SHUT_WR)
        self.assertEqual(receive_all(connection), b"GET /callback?code=1 HTTP/1.1\r\n\r\n")
        relay.close()
        self.assertEqual(self.warnings, [])

    def test_closes_when_the_box_stops_listening(self):
        self.start_relay(["cat"])
        self.box.listening.clear()
        self.assertTrue(self.box.closed.wait(WAIT_IN_SECONDS))
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", self.port), timeout=WAIT_IN_SECONDS).close()

    def test_closes_when_the_check_of_the_box_fails_unexpectedly(self):
        self.box.has_listener = mock.Mock(side_effect=ValueError("a malformed table"))
        relay = self.start_relay(["cat"])
        self.assertTrue(self.box.closed.wait(WAIT_IN_SECONDS))
        self.assertEqual(self.closed_relays, [relay])
        self.assertEqual(
            self.warnings,
            [f"the relay of port {self.port} stopped: ValueError('a malformed table')"],
        )
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", self.port), timeout=WAIT_IN_SECONDS).close()

    def test_closes_the_box_when_the_last_close_fails(self):
        self.box.has_listener = mock.Mock(side_effect=ValueError("a malformed table"))
        self.on_closed = mock.Mock(side_effect=RuntimeError("on_closed failed"))
        thread_ended = threading.Event()
        with mock.patch.object(threading, "excepthook", side_effect=lambda _: thread_ended.set()):
            self.start_relay(["cat"])
            self.assertTrue(thread_ended.wait(WAIT_IN_SECONDS))
        self.assertTrue(self.box.closed.is_set())

    def test_calls_on_closed_once_when_the_close_ends(self):
        relay = self.start_relay(["cat"])
        relay.close()
        relay.close()
        self.assertEqual(self.closed_relays, [relay])

    def test_a_later_close_waits_until_the_first_close_ends(self):
        in_on_closed = threading.Event()
        first_close_may_end = threading.Event()

        def wait_in_on_closed(closed_relay):
            self.closed_relays.append(closed_relay)
            in_on_closed.set()
            first_close_may_end.wait(WAIT_IN_SECONDS)

        self.on_closed = wait_in_on_closed
        relay = self.start_relay(["cat"])
        close_lock = relay._close_lock
        at_the_lock = threading.Event()
        later_close = threading.Thread(target=relay.close)

        class _SignalingLock:
            def __enter__(self):
                # The thread that watches the box can also close the relay.
                if threading.current_thread() is later_close:
                    at_the_lock.set()
                return close_lock.__enter__()

            def __exit__(self, *exc_info):
                return close_lock.__exit__(*exc_info)

        first_close = threading.Thread(target=relay.close)
        first_close.start()
        self.assertTrue(in_on_closed.wait(WAIT_IN_SECONDS))
        relay._close_lock = _SignalingLock()
        later_close.start()
        self.assertTrue(at_the_lock.wait(WAIT_IN_SECONDS))
        self.assertTrue(close_lock.locked())
        self.assertTrue(later_close.is_alive())
        first_close_may_end.set()
        later_close.join(WAIT_IN_SECONDS)
        self.assertFalse(later_close.is_alive())
        first_close.join(WAIT_IN_SECONDS)
        self.assertEqual(self.closed_relays, [relay])

    def test_calls_on_closed_when_the_relay_closes_itself(self):
        relay = self.start_relay(["cat"])
        self.box.listening.clear()
        self.assertTrue(self.box.closed.wait(WAIT_IN_SECONDS))
        self.assertEqual(self.closed_relays, [relay])

    def test_closes_when_the_tables_of_the_box_cannot_be_read(self):
        self.box.has_listener = mock.Mock(side_effect=CommandError("cannot read the table"))
        self.start_relay(["cat"])
        self.assertTrue(self.box.closed.wait(WAIT_IN_SECONDS))
        self.assertEqual(
            self.warnings, [f"the relay of port {self.port} stopped: cannot read the table"]
        )

    def test_gives_no_warning_for_the_tables_after_the_close(self):
        reading = threading.Event()
        relay_closed = threading.Event()

        def has_listener(*, port):
            reading.set()
            relay_closed.wait(WAIT_IN_SECONDS)
            raise CommandError("the box has stopped")

        self.box.has_listener = has_listener
        relay = self.start_relay(["cat"])
        self.assertTrue(reading.wait(WAIT_IN_SECONDS))
        relay.close()
        relay_closed.set()
        self.assertTrue(self.box.closed.wait(WAIT_IN_SECONDS))
        self.assertEqual(self.warnings, [])

    def test_closes_the_box_when_the_accept_fails(self):
        not_permitted = OSError(errno.EPERM, "Operation not permitted")
        with mock.patch.object(socket.socket, "accept", side_effect=not_permitted):
            relay = self.start_relay(["cat"])
            # The relay accepts when a client waits.
            self.connect()
            self.assertTrue(self.box.closed.wait(WAIT_IN_SECONDS))
        self.assertEqual(self.closed_relays, [relay])
        self.assertEqual(
            self.warnings,
            [f"the relay of port {self.port} stopped: [Errno 1] Operation not permitted"],
        )

    def test_refuses_a_port_in_use_on_the_host(self):
        with (
            socket.create_server(("127.0.0.1", self.port)),
            self.assertRaises(OSError) as raised,
        ):
            self.start_relay(["cat"])
        self.assertEqual(raised.exception.errno, errno.EADDRINUSE)
        self.assertFalse(self.box.closed.is_set())

    def test_frees_the_port_when_the_relay_cannot_start(self):
        # The relay of the port stops at its start and keeps the port, so the
        # relay of the callback has to free it.
        with (
            mock.patch.object(
                threading.Thread, "start", side_effect=RuntimeError("can't start new thread")
            ),
            self.assertRaisesRegex(OSError, "cannot start the thread"),
        ):
            self.start_relay(["cat"])
        with socket.create_server(("127.0.0.1", self.port)):
            pass
        self.assertEqual(
            self.warnings,
            [f"the relay of port {self.port} stopped: cannot start: can't start new thread"],
        )


class _FakeRelay:
    def __init__(self, *, box, image, project, port, docker_client, warn, on_closed):
        self.box = box
        self.image = image
        self.project = project
        self.port = port
        self.docker_client = docker_client
        self.closed = False
        self.during_close = lambda: None
        self._on_closed = on_closed
        self.close_calls = 0

    def report_closed(self):
        self._on_closed(self)

    def close(self):
        self.close_calls += 1
        if self.closed:
            return
        self.during_close()
        self.closed = True
        self.report_closed()


class CallbackRelayRegistryTest(unittest.TestCase):
    def open_box(self):
        box = _FakeBox()
        self.boxes.append(box)
        return box

    def make_registry(self, open_box):
        return callback_relay.CallbackRelayRegistry(
            origins=_ORIGINS,
            image=_IMAGE,
            project=_PROJECT,
            open_box=open_box,
            docker_client=TEST_DOCKER_CLIENT,
            warn=self.warnings.append,
        )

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

    def open_box_without_listener(self):
        box = self.open_box()
        box.listening.clear()
        return box

    def start_relay_for_port(self, *, port, registry=None):
        url = _sign_in_url(f"http://localhost:{port}/callback")
        (registry or self.registry).start_relay_for(url)

    def test_starts_a_relay_for_a_callback(self):
        self.start_relay_for_port(port=20000)
        [relay] = self.started
        self.assertIs(relay.box, self.boxes[0])
        self.assertEqual((relay.image, relay.project, relay.port), (_IMAGE, _PROJECT, 20000))
        self.assertIs(relay.docker_client, TEST_DOCKER_CLIENT)
        self.assertEqual(self.warnings, [])

    def test_ignores_a_link_of_another_origin(self):
        self.registry.start_relay_for("https://other.example/?redirect_uri=http://localhost:20000/")
        self.assertEqual(self.boxes, [])
        self.assertEqual(self.warnings, [])

    def test_warns_when_no_program_listens(self):
        self.start_relay_for_port(
            port=20000, registry=self.make_registry(self.open_box_without_listener)
        )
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
        self.start_relay_for_port(port=20000, registry=self.make_registry(open_box))
        self.assertEqual(
            self.warnings, ["the callback on port 20000 is not relayed: the box does not run"]
        )

    def test_warns_when_the_port_is_in_use(self):
        in_use = OSError(errno.EADDRINUSE, "Address already in use")
        with mock.patch.object(callback_relay, "CallbackRelay", side_effect=in_use):
            self.start_relay_for_port(port=20000)
        self.assertTrue(self.boxes[0].closed.is_set())
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("Address already in use", self.warnings[0])

    def test_replaces_the_relay_of_the_same_port(self):
        self.start_relay_for_port(port=20000)
        self.start_relay_for_port(port=20000)
        first, second = self.started
        self.assertTrue(first.closed)
        self.assertFalse(second.closed)
        self.assertIs(second.box, self.boxes[1])
        self.assertEqual(self.earlier_relays_closed, [True, True])

    def test_another_port_starts_while_a_relay_closes(self):
        self.start_relay_for_port(port=20000)
        other_start = threading.Thread(target=self.start_relay_for_port, kwargs={"port": 20001})
        ended_during_close = []

        def start_other_port():
            other_start.start()
            other_start.join(WAIT_IN_SECONDS)
            ended_during_close.append(not other_start.is_alive())

        self.started[0].during_close = start_other_port
        self.start_relay_for_port(port=20000)
        other_start.join()
        self.assertEqual(ended_during_close, [True])
        self.assertEqual([relay.port for relay in self.started], [20000, 20001, 20000])

    def test_keeps_the_relays_of_other_ports(self):
        self.start_relay_for_port(port=20000)
        self.start_relay_for_port(port=20001)
        self.assertEqual([relay.port for relay in self.started], [20000, 20001])
        self.assertFalse(any(relay.closed for relay in self.started))

    def test_close_closes_the_later_relays_when_a_close_raises(self):
        self.start_relay_for_port(port=20000)
        self.start_relay_for_port(port=20001)
        first, second = self.started
        first.during_close = mock.Mock(side_effect=RuntimeError("close failed"))
        second.during_close = mock.Mock(side_effect=RuntimeError("close failed"))
        with self.assertRaises(RuntimeError):
            self.registry.close()
        self.assertEqual((first.close_calls, second.close_calls), (1, 1))

    def test_close_closes_every_relay_and_stops_starting(self):
        self.start_relay_for_port(port=20000)
        self.start_relay_for_port(port=20001)
        self.registry.close()
        self.assertTrue(all(relay.closed for relay in self.started))
        self.start_relay_for_port(port=20002)
        self.assertEqual(len(self.boxes), 2)
        self.assertEqual(len(self.started), 2)

    def test_forgets_a_relay_that_closed_itself(self):
        self.start_relay_for_port(port=20000)
        [relay] = self.started
        relay.close()
        self.registry.close()
        self.assertEqual(relay.close_calls, 1)

    def test_a_late_close_keeps_the_new_relay_of_the_port(self):
        self.start_relay_for_port(port=20000)
        self.start_relay_for_port(port=20000)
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
            self.start_relay_for_port(port=20000, registry=registry)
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
        self.start_relay_for_port(port=20000)
        self.assertEqual(self.started, [])
        self.assertTrue(self.boxes[0].closed.is_set())
        self.assertEqual(self.warnings, [])


class BuildSidecarArgumentsTest(unittest.TestCase):
    def test_runs_a_sidecar_in_the_network_of_the_box(self):
        arguments = callback_relay._build_sidecar_arguments(
            box_id="c0ffee", project=_PROJECT, image=_IMAGE, port=20000
        )
        self.assertEqual(arguments[:3], ["run", "-i", "--rm"])
        options = arguments[3 : arguments.index(_IMAGE)]
        start = options.index("--network")
        self.assertEqual(options[start : start + 2], ["--network", "container:c0ffee"])
        label = options.index("--label")
        self.assertEqual(
            options[label : label + 2], ["--label", f"world.flokart.normalbox.project={_PROJECT}"]
        )
        self.assertEqual(arguments[arguments.index(_IMAGE) + 1 :], ["ncat", "127.0.0.1", "20000"])


def _run_docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=True).stdout


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to run the sidecar with Docker and the network",
)
class SidecarOnDockerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sidecar_image_id = sidecar_image.build(
            no_cache=False, docker_client=prepare_docker_client()
        )

    def running_ids(self):
        return _run_docker("ps", "-q", "--filter", f"ancestor={self.sidecar_image_id}").split()

    def start_relay(self, port):
        box = _FakeBox()
        box.container_id = self.container_id
        relay = callback_relay.CallbackRelay(
            box=box,
            image=self.sidecar_image_id,
            project=_PROJECT,
            port=port,
            docker_client=prepare_docker_client(),
            warn=self.warnings.append,
            on_closed=lambda _closed_relay: None,
        )
        self.addCleanup(relay.close)
        return relay

    def wait_until_nginx_answers(self):
        probe = ["exec", self.container_id, "wget", "-q", "-O", "/dev/null"]
        url = f"http://127.0.0.1:{self.port}/"
        deadline = time.monotonic() + WAIT_IN_SECONDS
        while True:
            try:
                _run_docker(*probe, url)
                return
            except subprocess.CalledProcessError:
                if time.monotonic() > deadline:
                    raise
            time.sleep(0.1)

    def setUp(self):
        self.port, self.eof_port = free_ports(2)
        # The pattern matches the default.conf of nginx:alpine 1.31.10.
        listen = f"s/listen  *80;/listen 127.0.0.1:{self.port};/"
        answer_after_the_end = (
            f"while true; do nc -l -s 127.0.0.1 -p {self.eof_port}"
            " -e sh -c 'cat >/dev/null; echo got-eof'; done"
        )
        self.container_id = _run_docker(
            "run",
            "-d",
            "--rm",
            _BOX_TEST_IMAGE,
            "sh",
            "-c",
            f"sed -i '{listen}' /etc/nginx/conf.d/default.conf"
            f" && {{ {answer_after_the_end} & }}"
            " && exec nginx -g 'daemon off;'",
        ).strip()
        self.addCleanup(_run_docker, "rm", "-f", self.container_id)
        self.wait_until_nginx_answers()
        # Other containers of the image can run on the daemon.
        self.other_ids = set(self.running_ids())
        self.warnings = []
        self.relay = self.start_relay(self.port)

    def sidecar_ids(self):
        return [
            container_id
            for container_id in self.running_ids()
            if container_id not in self.other_ids
        ]

    def wait_until_sidecar_count(self, count):
        deadline = time.monotonic() + WAIT_IN_SECONDS
        while len(self.sidecar_ids()) != count and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(len(self.sidecar_ids()), count)

    def connect(self):
        return open_connection(test=self, port=self.port)

    def receive_response(self, connection):
        received = b""
        while b"</html>" not in received:
            data = connection.recv(RECEIVE_SIZE)
            self.assertNotEqual(data, b"", f"the connection ended after {received!r}")
            received += data
        return received.partition(b"\r\n")[0]

    def test_ends_the_connection_when_the_box_closes_it_first(self):
        connection = self.connect()
        # nginx 1.31.10 closed the connection first after it answered HTTP/1.0.
        connection.sendall(b"GET / HTTP/1.0\r\n\r\n")
        # The test does not end its side of the connection.
        received = receive_all(connection)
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
        self.assertEqual(receive_all(connection), b"")
        self.wait_until_sidecar_count(0)
        self.assertEqual(self.warnings, [])

    def test_passes_the_end_of_the_request_to_the_box(self):
        self.start_relay(self.eof_port)
        connection = open_connection(test=self, port=self.eof_port)
        connection.sendall(b"request")
        connection.shutdown(socket.SHUT_WR)
        self.assertEqual(receive_all(connection), b"got-eof\n")
        self.assertEqual(self.warnings, [])

    def test_ends_the_sidecar_when_the_client_closes_first(self):
        self.start_relay(self.eof_port)
        connection = open_connection(test=self, port=self.eof_port)
        connection.sendall(b"request")
        self.wait_until_sidecar_count(1)
        connection.close()
        # The box closes the connection after it reads the end, and the
        # sidecar ends with it.
        self.wait_until_sidecar_count(0)
        self.assertEqual(self.warnings, [])
