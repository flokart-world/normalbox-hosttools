"""Sends each request to a proxy on its own connection, and prints the answers.

The first argument is the host name of the proxy, and the second one is its
port. The standard input is a JSON list of the requests. The output is a JSON
list of the answers. Each request and each answer is a text in which each
character is 1 byte.
"""

import json
import socket
import sys
import time

_READY_TIMEOUT_IN_SECONDS = 30
_ANSWER_TIMEOUT_IN_SECONDS = 30
_RETRY_INTERVAL_IN_SECONDS = 0.2
_RECEIVE_SIZE_IN_BYTES = 65536


def connect(socket_address):
    """Returns a connection to the proxy, and waits for a proxy that does not listen yet."""
    deadline = time.monotonic() + _READY_TIMEOUT_IN_SECONDS
    while True:
        try:
            return socket.create_connection(socket_address, timeout=_ANSWER_TIMEOUT_IN_SECONDS)
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(_RETRY_INTERVAL_IN_SECONDS)


def ask(socket_address, request):
    with connect(socket_address) as connection:
        connection.sendall(request.encode("iso-8859-1"))
        answer = b""
        while chunk := connection.recv(_RECEIVE_SIZE_IN_BYTES):
            answer += chunk
    return answer.decode("iso-8859-1")


proxy_socket_address = (sys.argv[1], int(sys.argv[2]))
print(json.dumps([ask(proxy_socket_address, request) for request in json.load(sys.stdin)]))
