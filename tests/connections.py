import contextlib
import errno
import socket

WAIT_IN_SECONDS = 10
RECEIVE_SIZE = 65536


def free_ports(count):
    # The probes stay open until the last port is chosen, because the kernel
    # can give the port of a closed probe to the next probe.
    with contextlib.ExitStack() as probes:
        return [
            probes.enter_context(socket.create_server(("127.0.0.1", 0))).getsockname()[1]
            for _ in range(count)
        ]


def free_port():
    return free_ports(1)[0]


def assert_port_in_use(*, test, port):
    with test.assertRaises(OSError) as raised:
        socket.create_server(("127.0.0.1", port)).close()
    test.assertEqual(raised.exception.errno, errno.EADDRINUSE)


def receive_all(connection):
    received = b""
    while data := connection.recv(RECEIVE_SIZE):
        received += data
    return received


def open_connection(*, test, port):
    connection = socket.create_connection(("127.0.0.1", port), timeout=WAIT_IN_SECONDS)
    test.addCleanup(connection.close)
    return connection
