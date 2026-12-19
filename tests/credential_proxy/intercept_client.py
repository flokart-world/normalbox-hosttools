"""Sends each request to the proxy over TLS on its own connection, and prints the answers.

The first argument is the intercepted host, and the second one is the file
of the certificate of the CA. The standard input is a JSON list of the
requests. Each request has the name that the client sends in SNI and the
text of the request. The output is a JSON list of the answers. An answer is
the text of the answer, or null when the proxy rejects the handshake with
the alert unrecognized_name, as `ssl_reject_handshake` of nginx does. Each
other TLS error stops the client.
"""

import json
import socket
import ssl
import sys
import time

_PORT = 443
_READY_TIMEOUT_IN_SECONDS = 30
_ANSWER_TIMEOUT_IN_SECONDS = 30
_RETRY_INTERVAL_IN_SECONDS = 0.2
_RECEIVE_SIZE_IN_BYTES = 65536
# The reason that the ssl module of Python gives for the alert.
_UNRECOGNIZED_NAME = "TLSV1_UNRECOGNIZED_NAME"


def connect(host):
    """Returns a connection to the proxy, and waits for a proxy that does not listen yet."""
    deadline = time.monotonic() + _READY_TIMEOUT_IN_SECONDS
    while True:
        try:
            return socket.create_connection((host, _PORT), timeout=_ANSWER_TIMEOUT_IN_SECONDS)
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(_RETRY_INTERVAL_IN_SECONDS)


def ask(*, host, context, server_name, request):
    with connect(host) as connection:
        try:
            tls = context.wrap_socket(connection, server_hostname=server_name)
        except ssl.SSLError as error:
            if error.reason == _UNRECOGNIZED_NAME:
                return None
            raise
        with tls:
            tls.sendall(request.encode("iso-8859-1"))
            answer = b""
            while chunk := tls.recv(_RECEIVE_SIZE_IN_BYTES):
                answer += chunk
    return answer.decode("iso-8859-1")


def main():
    host, ca_file = sys.argv[1:]
    context = ssl.create_default_context(cafile=ca_file)
    # A request for another host must reach the proxy, so the client does
    # not compare the name with the certificate.
    context.check_hostname = False
    answers = [
        ask(host=host, context=context, server_name=server_name, request=request)
        for server_name, request in json.load(sys.stdin)
    ]
    json.dump(answers, sys.stdout)


if __name__ == "__main__":
    main()
