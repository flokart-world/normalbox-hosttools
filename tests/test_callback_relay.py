import os
import socket
import sys
import unittest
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


@unittest.skipUnless(sys.byteorder == "little", "the fixtures are of a little-endian CPU")
class BoxHasListenerOnTablesTest(unittest.TestCase):
    def has_listener(self, **tables):
        """Returns the result for the tables of /proc/<pid>/net in `tables`.

        A table that is not in `tables` does not exist.
        """
        texts = {name: _HEADER + rows for name, rows in tables.items()}

        def read_text(path):
            if path.name not in texts:
                raise FileNotFoundError(path)
            return texts[path.name]

        with mock.patch.object(callback_relay.Path, "read_text", read_text):
            return callback_relay.box_has_listener(1234, port=_PORT)

    def test_finds_a_listener_on_the_loopback_address(self):
        self.assertTrue(
            self.has_listener(tcp=_row(local_address=f"{_LOOPBACK}:4E20", state=_LISTEN), tcp6="")
        )

    def test_finds_a_listener_on_all_addresses(self):
        self.assertTrue(self.has_listener(tcp=_row(local_address=f"{_ANY}:4E20", state=_LISTEN)))

    def test_finds_a_listener_on_all_ipv6_addresses(self):
        self.assertTrue(
            self.has_listener(tcp6=_row(local_address=f"{_IPV6_ANY}:4E20", state=_LISTEN))
        )

    def test_finds_a_listener_on_the_mapped_loopback_address(self):
        self.assertTrue(
            self.has_listener(
                tcp6=_row(local_address=f"{_IPV6_MAPPED_LOOPBACK}:4E20", state=_LISTEN)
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

    def test_finds_no_listener_in_a_process_that_does_not_exist(self):
        self.assertFalse(self.has_listener())

    def test_reports_a_table_that_cannot_be_read(self):
        denied = PermissionError("denied")
        with (
            mock.patch.object(callback_relay.Path, "read_text", side_effect=denied),
            self.assertRaisesRegex(CommandError, "cannot read /proc/1234/net/tcp: denied"),
        ):
            callback_relay.box_has_listener(1234, port=_PORT)


def _kernel_has_ipv6() -> bool:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::", 0))
    except OSError:
        return False
    return True


class BoxHasListenerOnTheKernelTest(unittest.TestCase):
    def assert_found_after_listen(self, server):
        port = server.getsockname()[1]
        self.assertFalse(callback_relay.box_has_listener(os.getpid(), port=port))
        server.listen()
        self.assertTrue(callback_relay.box_has_listener(os.getpid(), port=port))

    def test_finds_a_listener_on_the_loopback_address(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.bind(("127.0.0.1", 0))
            self.assert_found_after_listen(server)

    @unittest.skipUnless(_kernel_has_ipv6(), "the kernel has no IPv6")
    def test_finds_a_listener_on_all_ipv6_addresses(self):
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as server:
            server.bind(("::", 0))
            self.assert_found_after_listen(server)


if __name__ == "__main__":
    unittest.main()
