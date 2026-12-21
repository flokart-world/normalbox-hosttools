"""A registry of CNCF Distribution and its realm, which answer the proxy in a test.

The options give the host and the port of the registry, the mode of the
registry, the host of the realm, the credentials of Basic that the realm
accepts, and the directory of the certificates. The directory has
`<host>.crt` and `<host>.key` of each host. The realm listens on the port
443.

The mode selects the answer of the registry to a request without a token
from the realm:

- `bearer`: 401 with a challenge of Bearer that names the realm. The realm
  has a query, as some realms have.
- `basic`: 401 with a challenge of Basic.
- `broken`: 500.
- `open`: the answer to a request with a token, because this registry needs
  no token.

The registry answers a request with a token from the realm with 200 and a
JSON object that describes the request. It answers a request for the
repository `denied` with 401 and a challenge, as a registry does for a token
without the scope of the request. It answers `POST` for
`/v2/<name>/blobs/uploads/` with 202 instead, and with the URL of the upload
in `Location`. The URL has the host of the request, as the URL of CNCF
Distribution has when its option `relativeurls` is false.

The realm answers `/token` with a new token for each request, and records the
request. The answer depends on the names of the repositories in the scopes:

- `rejected`: 401.
- `short`: a token that expires in `SHORT_LIFETIME_IN_SECONDS`.
- `plain`: a token in `access_token`, without `expires_in`.
- `invalid`: a value that is not a token.
- Another repository: a token that expires in `LIFETIME_IN_SECONDS`.

`/calls` of the realm gives the recorded requests of the realm, and the
number of the requests of the registry for `/v2/` without a token.
"""

import argparse
import base64
import http.server
import json
import ssl
import threading
import urllib.parse

LIFETIME_IN_SECONDS = 300
SHORT_LIFETIME_IN_SECONDS = 10
REALM_QUERY = "account=test"
UPLOAD_ID = "0f"
_RECEIVE_SIZE_IN_BYTES = 65536


class _State:
    def __init__(self):
        self.lock = threading.Lock()
        self.tokens = set()
        self.realm_calls = []
        self.challenge_count = 0


def _read_body(handler):
    """Returns the number of bytes of the body and whether it came in chunks."""
    if handler.headers.get("Transfer-Encoding", "").lower() == "chunked":
        size = 0
        while True:
            chunk_size = int(handler.rfile.readline().split(b";")[0], 16)
            if chunk_size == 0:
                while handler.rfile.readline() not in (b"\r\n", b"\n", b""):
                    pass
                return size, True
            remaining = chunk_size
            while remaining:
                remaining -= len(handler.rfile.read(min(remaining, _RECEIVE_SIZE_IN_BYTES)))
            size += chunk_size
            handler.rfile.readline()
    length = int(handler.headers.get("Content-Length", "0"))
    remaining = length
    while remaining:
        remaining -= len(handler.rfile.read(min(remaining, _RECEIVE_SIZE_IN_BYTES)))
    return length, False


def _answer(handler, status, *, body=None, headers=()):
    data = b"" if body is None else json.dumps(body).encode()
    handler.send_response(status)
    for name, value in headers:
        handler.send_header(name, value)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(data)


def _cncf_distribution_handler(*, state, mode, realm_host):
    bearer_challenge = (
        f'Bearer realm="https://{realm_host}/token?{REALM_QUERY}",service="test-registry"'
    )
    challenge_by_mode = {"bearer": bearer_challenge, "basic": 'Basic realm="registry"'}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle_any(self):
            size, chunked = _read_body(self)
            authorization = self.headers.get("Authorization", "")
            token = authorization.removeprefix("Bearer ")
            with state.lock:
                valid = authorization.startswith("Bearer ") and token in state.tokens
                if not authorization and self.path == "/v2/":
                    state.challenge_count += 1
            if mode == "broken" and not valid:
                _answer(self, 500)
                return
            if (mode != "open" and not valid) or self.path.startswith("/v2/denied/"):
                _answer(self, 401, headers=[("WWW-Authenticate", challenge_by_mode.get(mode, ""))])
                return
            if self.command == "POST" and self.path.endswith("/blobs/uploads/"):
                location = f"https://{self.headers['Host']}{self.path}{UPLOAD_ID}"
                _answer(self, 202, headers=[("Location", location)])
                return
            _answer(
                self,
                200,
                body={
                    "method": self.command,
                    "path": self.path,
                    "authorization": authorization,
                    "body_size": size,
                    "chunked": chunked,
                },
            )

        do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any

        def log_message(self, *args):
            pass

    return Handler


def _token_answer(token, scopes):
    if any(":invalid:" in scope for scope in scopes):
        return {"token": "not a token"}
    if any(":plain:" in scope for scope in scopes):
        return {"access_token": token}
    if any(":short:" in scope for scope in scopes):
        return {"token": token, "expires_in": SHORT_LIFETIME_IN_SECONDS}
    return {"token": token, "expires_in": LIFETIME_IN_SECONDS}


def _realm_handler(*, state, credentials):
    expected = "Basic " + base64.b64encode(credentials.encode()).decode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            if url.path == "/calls":
                with state.lock:
                    body = {"realm": state.realm_calls, "challenge_count": state.challenge_count}
                _answer(self, 200, body=body)
                return
            query = urllib.parse.parse_qs(url.query)
            scopes = query.get("scope", [])
            accepted = self.headers.get("Authorization") == expected
            with state.lock:
                state.realm_calls.append(
                    {
                        "account": query.get("account"),
                        "service": query.get("service"),
                        "scopes": scopes,
                        "accepted": accepted,
                    }
                )
                token = f"token-{len(state.realm_calls)}"
            if not accepted or any(":rejected:" in scope for scope in scopes):
                _answer(self, 401)
                return
            with state.lock:
                state.tokens.add(token)
            _answer(self, 200, body=_token_answer(token, scopes))

        def log_message(self, *args):
            pass

    return Handler


def _serve(*, port, handler, host, certificate_dir):
    server = http.server.ThreadingHTTPServer(("", port), handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(f"{certificate_dir}/{host}.crt", f"{certificate_dir}/{host}.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


def main():
    parser = argparse.ArgumentParser()
    for option in ("--host", "--mode", "--realm-host", "--credentials", "--certificate-dir"):
        parser.add_argument(option, required=True)
    parser.add_argument("--port", type=int, required=True)
    options = parser.parse_args()
    state = _State()
    _serve(
        port=443,
        handler=_realm_handler(state=state, credentials=options.credentials),
        host=options.realm_host,
        certificate_dir=options.certificate_dir,
    )
    _serve(
        port=options.port,
        handler=_cncf_distribution_handler(
            state=state, mode=options.mode, realm_host=options.realm_host
        ),
        host=options.host,
        certificate_dir=options.certificate_dir,
    ).join()


if __name__ == "__main__":
    main()
