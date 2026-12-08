"""Generates the configuration of the credential proxy.

The proxy is nginx. It accepts a request from the box only with the proxy
token, and relays the request to an upstream with the secret of the
upstream. The box gets the proxy token and never a secret.

The secret stays in its file on the host. The proxy runs with the uid of
the Unix user of the host, so that it can read the file through a
read-only bind mount, and `bearer.js` of this package reads the file for
each request. No copy of the secret is made.

The values are written into the configuration without quoting rules of
nginx, so every value must have a form that needs no quoting. This module
checks the URLs. The names of the upstreams follow the rule of
entry_names.py, which `trust.py` checks, and the proxy token comes from
`tokens.generate_token`.
"""

import re
from collections.abc import Sequence
from pathlib import Path
from typing import assert_never

from ..errors import CommandError
from ..trust import TRUST_FILE_NAME, Upstream, UpstreamType

CONFIG_TARGET = "/etc/nginx/conf.d/default.conf"
SCRIPT_SOURCE = Path(__file__).parent / "bearer.js"
SCRIPT_TARGET = "/etc/nginx/njs/bearer.js"
SECRET_DIR_TARGET = "/run/secrets"
# The nginx.conf of nginx:1.31.10-alpine has no include in the main
# context, where load_module must be.
COMMAND = ("nginx", "-g", "daemon off; load_module modules/ngx_http_js_module.so;")
# nginx 1.31.10 of the image writes its PID file and temporary files there,
# and a process without root cannot write the directories of the image.
WRITABLE_DIRS = ("/run", "/var/cache/nginx")

# A git push over HTTPS sends the whole pack in 1 request.
_MAX_REQUEST_BODY = "1g"
# An upstream can take longer than the default of 60s to answer a request.
_READ_TIMEOUT = "300s"
# nginx 1.31.10 rejects a certificate that an intermediate CA signs when the
# depth is 1, which is the default.
_VERIFY_DEPTH = 3
# The CA bundle of nginx:1.31.10-alpine.
_CA_CERTIFICATES = "/etc/ssl/certs/ca-certificates.crt"

# A label of the host name has at most 63 characters (RFC 1035).
_HOST_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
# The URL has no path, so proxy_pass relays the URI of the request as it is.
_URL_RE = re.compile(
    rf"https://(?P<host>{_HOST_LABEL}(\.{_HOST_LABEL})*)(:(?P<port>[0-9]{{1,5}}))?"
)
_URL_RULE = "the form https://host[:port], with a lowercase host name and no path"

_BEARER_SECRET_RE = re.compile(r"[A-Za-z0-9._~+/-]+=*")
_BEARER_SECRET_RULE = "the form of b64token in RFC 6750"


_MAX_PORT = 65535


def _validate_url(upstream: Upstream) -> None:
    match = _URL_RE.fullmatch(upstream.url)
    port = match and match["port"]
    if not match or (port is not None and not 1 <= int(port) <= _MAX_PORT):
        raise CommandError(
            f"url of upstream {upstream.name} in {TRUST_FILE_NAME} must have {_URL_RULE}"
        )


def secret_target(upstream: Upstream) -> str:
    """Returns the path at which the proxy reads the secret of `upstream`."""
    return f"{SECRET_DIR_TARGET}/{upstream.name}"


def _validate_bearer_secret(upstream: Upstream) -> None:
    # The proxy checks the secret again for each request. This check stops
    # the run at the start, with a message for the user.
    if not _BEARER_SECRET_RE.fullmatch(upstream.read_secret()):
        raise CommandError(
            f"{upstream.secret_path} must hold a secret that has {_BEARER_SECRET_RULE}"
        )


def _build_server_block(*, upstream: Upstream, proxy_token: str) -> str:
    _validate_url(upstream)
    match upstream.type:
        case UpstreamType.BEARER:
            _validate_bearer_secret(upstream)
        case _:
            assert_never(upstream.type)
    location = [
        f"set $normalbox_upstream {upstream.name};",
        f"set $normalbox_secret_file {secret_target(upstream)};",
        # bearer.js throws when it cannot give the secret, and njs 1.0.2 of
        # nginx 1.31.10 then leaves the variable empty. The proxy answers with
        # its own error, so that the box does not interpret the 401 of the
        # upstream as a wrong secret.
        'if ($normalbox_authorization = "") {',
        f'    return 502 "the proxy cannot read the secret of {upstream.name}\\n";',
        "}",
        f"proxy_pass {upstream.url};",
        "proxy_set_header Authorization $normalbox_authorization;",
        "proxy_ssl_server_name on;",
        "proxy_ssl_verify on;",
        f"proxy_ssl_verify_depth {_VERIFY_DEPTH};",
        f"proxy_ssl_trusted_certificate {_CA_CERTIFICATES};",
    ]
    location_text = "".join(f"        {line}\n" for line in location)
    return (
        "server {\n"
        "    listen 80;\n"
        f"    server_name {upstream.name};\n"
        "\n"
        f'    if ($http_authorization != "Bearer {proxy_token}") {{\n'
        '        return 401 "Unauthorized\\n";\n'
        "    }\n"
        "\n"
        "    location / {\n"
        f"{location_text}"
        "    }\n"
        "}\n"
    )


def build_config(*, upstreams: Sequence[Upstream], proxy_token: str) -> str:
    """Returns the nginx configuration that relays to `upstreams`.

    `proxy_token` must come from `tokens.generate_token`. The box reaches an
    upstream through the proxy by the name of the upstream as the host name.
    The proxy reads the secret of an upstream at `secret_target(upstream)`.

    Raises CommandError when the URL of an upstream does not have the form
    that this module accepts, or when its secret cannot be read or does not
    have the form of its type.
    """
    servers = [
        _build_server_block(upstream=upstream, proxy_token=proxy_token) for upstream in upstreams
    ]
    return "\n".join(
        [
            f"js_import bearer from {SCRIPT_TARGET};\n"
            "js_set $normalbox_authorization bearer.authorization;\n"
            f"client_max_body_size {_MAX_REQUEST_BODY};\n"
            f"proxy_read_timeout {_READ_TIMEOUT};\n",
            'server {\n    listen 80 default_server;\n    return 404 "Not Found\\n";\n}\n',
            *servers,
        ]
    )
