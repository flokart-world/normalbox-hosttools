import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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


@unittest.skipUnless(sys.byteorder == "little", "the fixtures are of a little-endian CPU")
class HasListenerOnTablesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # The directory stands for the directory of the process in /proc.
        self.proc_dir = Path(tmp.name)
        (self.proc_dir / "net").mkdir()

    def has_listener(self, **tables):
        """Returns the result for the tables of net/ in `tables`.

        A table that is not in `tables` does not exist.
        """
        for name, rows in tables.items():
            (self.proc_dir / "net" / name).write_text(_HEADER + rows)
        proc_dir_fd = _open_directory(self.proc_dir)
        with callback_relay.BoxProcess(pid=1234, proc_dir_fd=proc_dir_fd) as process:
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
        return callback_relay.BoxProcess(pid=pid, proc_dir_fd=_open_directory(f"/proc/{pid}"))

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
            callback_relay.BoxProcess(pid=child.pid, proc_dir_fd=proc_dir_fd) as process,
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
        _, capture = self.open_with_pids(self.child.pid, self.child.pid)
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
