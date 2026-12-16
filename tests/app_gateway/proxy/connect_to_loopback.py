"""Connects to a port of the loopback address 127.0.0.1.

The first argument is the port. The second one is the timeout of the
connection in seconds. The third one is the exit status for a connection
that fails.
"""

import socket
import sys

port, timeout_in_seconds, error_exit_status = map(int, sys.argv[1:])
try:
    socket.create_connection(("127.0.0.1", port), timeout=timeout_in_seconds).close()
except OSError:
    sys.exit(error_exit_status)
