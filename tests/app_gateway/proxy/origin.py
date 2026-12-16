"""Answers each request with the response that the path of the request names.

The name is the last segment of the path. A request that names no response
gets the status 404.

Prints each request that it receives as a line of JSON. The first argument is
the port on which it listens.
"""

import json
import socket
import sys
import threading
from types import MappingProxyType
from urllib.parse import urlsplit

_RECEIVE_SIZE_IN_BYTES = 65536
_UNKNOWN_NAME_RESPONSE = b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n"

RESPONSES = MappingProxyType(
    {
        "plain": b"HTTP/1.1 200 OK\r\nX-A: a\r\nX-B: b\r\nContent-Length: 2\r\n\r\nok",
        # Chrome 159.0.8154.58 read the carriage return as the end of the status
        # line, and so read the challenge as a field.
        "challenge-in-the-reason-phrase": (
            b'HTTP/1.1 407 x\rProxy-Authenticate: Basic realm="r"\r\nContent-Length: 0\r\n\r\n'
        ),
        "status-407": (
            b'HTTP/1.1 407 P\r\nProxy-Authenticate: Basic realm="r"\r\nContent-Length: 0\r\n\r\n'
        ),
        "challenge-without-the-status": (
            b"HTTP/1.1 200 OK\r\nProxy-Authenticate: Negotiate\r\nContent-Length: 0\r\n\r\n"
        ),
        "fields-after-an-empty-line-of-a-carriage-return": (
            b"HTTP/1.1 200 OK\r\nX-A: a\r\r\r\nX-B: b\r\nContent-Length: 0\r\n\r\n"
        ),
        "line-that-starts-with-a-carriage-return": (
            b"HTTP/1.1 200 OK\r\nX-A: a\r\n\rX-B: b\r\nContent-Length: 0\r\n\r\n"
        ),
        "line-that-is-not-a-field": (
            b"HTTP/1.1 200 OK\r\nX-A: a\r\nBad Line\r\nX-B: b\r\nContent-Length: 0\r\n\r\n"
        ),
        "nul-in-a-field": b"HTTP/1.1 200 OK\r\nX-A: a\x00b\r\nContent-Length: 0\r\n\r\n",
        "folded-field": b"HTTP/1.1 200 OK\r\nX-A: a\r\n X-B: b\r\nContent-Length: 0\r\n\r\n",
        "fields-of-the-connection": (
            b"HTTP/1.1 200 OK\r\nConnection: X-Hop\r\nX-Hop: 1\r\nKeep-Alive: timeout=5\r\n"
            b"Content-Length: 0\r\n\r\n"
        ),
        "content-length-that-is-no-number": (
            b"HTTP/1.1 200 OK\r\nContent-Length: 1_0\r\n\r\n0123456789"
        ),
        "2-content-lengths": b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\nab",
        "transfer-coding-other-than-chunked": (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip, chunked\r\n\r\n5\r\nabcde\r\n0\r\n\r\n"
        ),
    }
)


def handle(connection):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = connection.recv(_RECEIVE_SIZE_IN_BYTES)
        if not chunk:
            break
        data += chunk
    print(json.dumps(data.decode("iso-8859-1")), flush=True)
    words = data.split(b" ", 2)
    path = urlsplit(words[1].decode("iso-8859-1")).path if len(words) == 3 else ""
    connection.sendall(RESPONSES.get(path.rpartition("/")[2], _UNKNOWN_NAME_RESPONSE))
    connection.close()


server = socket.create_server(("0.0.0.0", int(sys.argv[1])))
while True:
    accepted, _ = server.accept()
    threading.Thread(target=handle, args=(accepted,), daemon=True).start()
