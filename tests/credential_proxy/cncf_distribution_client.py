"""Sends requests for a registry of CNCF Distribution to the proxy, and prints the answers.

The options give the host of the registry for the box, its port, the scheme,
the file of the certificate of the CA, and the host of the realm. With the
scheme `https`, the host is an intercepted host. With `http`, the host is
the name of the upstream. The client asks the realm over TLS with either
scheme. The standard input is a JSON list of the requests. A request has
the following keys:

- `method` and `path`, which the client sends to the proxy.
- `credentials`, which is optional. The client sends it as the credentials
  of Basic.
- `body_size`, which is optional. The client sends a body of this many bytes,
  in chunks when `chunked` is true.
- `realm_calls`, which is optional. With true, the client asks the realm for
  its recorded requests instead, and ignores the other keys.

The output is a JSON list of the answers. An answer has `status`, `headers`
with lowercase names, and `body`.
"""

import argparse
import base64
import http.client
import json
import ssl
import sys
import time

_READY_TIMEOUT_IN_SECONDS = 30
_ANSWER_TIMEOUT_IN_SECONDS = 60
_RETRY_INTERVAL_IN_SECONDS = 0.2
CHUNK_SIZE_IN_BYTES = 65536


def _chunks(size):
    while size:
        chunk = min(size, CHUNK_SIZE_IN_BYTES)
        yield b"x" * chunk
        size -= chunk


def _connect(*, scheme, host, port, context):
    if scheme == "http":
        return http.client.HTTPConnection(host, port, timeout=_ANSWER_TIMEOUT_IN_SECONDS)
    return http.client.HTTPSConnection(
        host, port, context=context, timeout=_ANSWER_TIMEOUT_IN_SECONDS
    )


def _send(*, scheme, host, port, context, method, path, headers, body=None, chunked=False):
    deadline = time.monotonic() + _READY_TIMEOUT_IN_SECONDS
    while True:
        connection = _connect(scheme=scheme, host=host, port=port, context=context)
        try:
            connection.connect()
            break
        except OSError:
            connection.close()
            if time.monotonic() > deadline:
                raise
            time.sleep(_RETRY_INTERVAL_IN_SECONDS)
    try:
        connection.request(method, path, body=body, headers=headers, encode_chunked=chunked)
        response = connection.getresponse()
        return {
            "status": response.status,
            "headers": {name.lower(): value for name, value in response.getheaders()},
            "body": response.read().decode(),
        }
    finally:
        connection.close()


def _ask(request, *, scheme, host, port, context, realm_host):
    if request.get("realm_calls"):
        return _send(
            scheme="https",
            host=realm_host,
            port=443,
            context=context,
            method="GET",
            path="/calls",
            headers={},
        )
    headers = {}
    if "credentials" in request:
        encoded = base64.b64encode(request["credentials"].encode()).decode()
        headers["Authorization"] = f"Basic {encoded}"
    size = request.get("body_size")
    chunked = request.get("chunked", False)
    body = None
    if size is not None:
        body = _chunks(size) if chunked else b"x" * size
        if not chunked:
            headers["Content-Length"] = str(size)
    return _send(
        scheme=scheme,
        host=host,
        port=port,
        context=context,
        method=request["method"],
        path=request["path"],
        headers=headers,
        body=body,
        chunked=chunked,
    )


def main():
    parser = argparse.ArgumentParser()
    for option in ("--host", "--ca-file", "--realm-host"):
        parser.add_argument(option, required=True)
    parser.add_argument("--scheme", choices=["http", "https"], required=True)
    parser.add_argument("--port", type=int, required=True)
    options = parser.parse_args()
    context = ssl.create_default_context(cafile=options.ca_file)
    answers = [
        _ask(
            request,
            scheme=options.scheme,
            host=options.host,
            port=options.port,
            context=context,
            realm_host=options.realm_host,
        )
        for request in json.load(sys.stdin)
    ]
    json.dump(answers, sys.stdout)


if __name__ == "__main__":
    main()
