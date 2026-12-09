"""Connects to a TCP port, and prints the outcome."""

import errno
import socket
import sys

TIMEOUT_IN_SECONDS = 5

address, port = sys.argv[1], int(sys.argv[2])
try:
    socket.create_connection((address, port), timeout=TIMEOUT_IN_SECONDS).close()
except TimeoutError:
    print("timeout")
except OSError as error:
    print(errno.errorcode[error.errno])
else:
    print("connected")
