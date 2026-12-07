"""Opens and reads the connections to a relay on the host in a test."""

import contextlib
import errno
import socket

# Bounds each wait of a test for the threads of the relay.
WAIT_IN_SECONDS = 10
RECEIVE_SIZE = 65536


def free_ports(count):
    """Returns `count` different ports on 127.0.0.1 of the host that no socket uses at the call."""
    # The probes stay open until the last port is chosen, because the kernel
    # can give the port of a closed probe to the next probe.
    with contextlib.ExitStack() as probes:
        return [
            probes.enter_context(socket.create_server(("127.0.0.1", 0))).getsockname()[1]
            for _ in range(count)
        ]


def free_port():
    """Returns a port on 127.0.0.1 of the host that no socket uses at the call."""
    return free_ports(1)[0]


def assert_port_in_use(*, test, port):
    """Asserts in `test` that a socket holds `port` on 127.0.0.1 of the host."""
    with test.assertRaises(OSError) as raised:
        socket.create_server(("127.0.0.1", port)).close()
    test.assertEqual(raised.exception.errno, errno.EADDRINUSE)


def receive_all(connection):
    """Returns the data of `connection` until its end."""
    received = b""
    while data := connection.recv(RECEIVE_SIZE):
        received += data
    return received


def open_connection(*, test, port):
    """Returns a connection to `port` on the host, which `test` closes at its end."""
    connection = socket.create_connection(("127.0.0.1", port), timeout=WAIT_IN_SECONDS)
    test.addCleanup(connection.close)
    return connection
