"""Opens and reads the connections to a relay on the host in a test."""

import socket

# Bounds each wait of a test for the threads of the relay.
WAIT_IN_SECONDS = 10
RECEIVE_SIZE = 65536


def free_port():
    """Returns a port on 127.0.0.1 of the host that no socket uses at the call."""
    with socket.create_server(("127.0.0.1", 0)) as probe:
        return probe.getsockname()[1]


def receive_all(connection):
    """Returns the data of `connection` until its end."""
    received = b""
    while data := connection.recv(RECEIVE_SIZE):
        received += data
    return received


def open_connection(test, port):
    """Returns a connection to `port` on the host, which `test` closes at its end."""
    connection = socket.create_connection(("127.0.0.1", port), timeout=WAIT_IN_SECONDS)
    test.addCleanup(connection.close)
    return connection
