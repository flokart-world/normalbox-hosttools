"""Generates the configuration of the credential proxy.

The proxy is nginx. It accepts a request from the box only with the proxy
token, and relays the request to an upstream with the secret of the
upstream. The box gets the proxy token and never a secret.

The secret stays in its file on the host. The proxy runs with the uid of
the Unix user of the host, so that it can read the file through a
read-only bind mount, and `credential.js` of this package reads the file
for each request. No copy of the secret is made.

The values are written into the configuration without quoting rules of
nginx, so every value must have a form that needs no quoting. This module
checks the URLs and the header names. The names of the upstreams follow the rule of
entry_names.py, which `trust.py` checks, and the proxy tokens come from
`tokens.generate_token`.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import assert_never

from ..errors import CommandError
from ..terminal_text import quote_untrusted_path
from ..trust import TRUST_FILE_NAME, BearerType, CustomType, Upstream

CONFIG_TARGET = "/etc/nginx/conf.d/default.conf"
SCRIPT_SOURCE = Path(__file__).parent / "credential.js"
SCRIPT_TARGET = "/etc/nginx/njs/credential.js"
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
# The rule is narrower than a field value of RFC 9110 (section 5.5), which
# also allows the space and HTAB between other characters, and the bytes
# from 0x80. This version does not allow them, so that the rule is simple.
_CUSTOM_SECRET_RE = re.compile(r"[\x21-\x7e]+")
_CUSTOM_SECRET_RULE = "only the visible characters of ASCII, without the space"

# The methods that RFC 9110 defines as safe, without OPTIONS and TRACE. The
# programs that call an API do not need OPTIONS, which a browser sends
# before a request across origins. nginx 1.31.10 answers TRACE itself.
_READ_ONLY_METHODS = ("GET", "HEAD")

# The form is narrower than a token of RFC 9110 (section 5.6.2), because the
# name is written into the configuration without quoting.
_HEADER_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]*")
# RFC 9110 lists Proxy-Connection, Keep-Alive, TE, Transfer-Encoding and
# Upgrade as headers for 1 connection, which an intermediary removes before
# it relays a message, and Connection names such headers (section 7.6.1).
# Host selects the target of the request (section 7.2), and Content-Length
# and Trailer describe the content and the trailers of the message (sections
# 8.6 and 6.6.2). So the proxy does not put a secret into these headers.
_RESERVED_HEADER_NAMES = frozenset(
    {
        "connection",
        "content-length",
        "host",
        "keep-alive",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_HEADER_NAME_RULE = (
    "a header name of letters, digits and '-' that starts with a letter, other than: "
    + ", ".join(sorted(_RESERVED_HEADER_NAMES))
)


_MAX_PORT = 65535


@dataclass(frozen=True)
class ProxyTokens:
    """The proxy tokens of a run.

    Each upstream accepts `workspace`. An upstream that has a token in
    `upstreams` also accepts that token, and no other upstream accepts it.
    Each token must come from `tokens.generate_token`.
    """

    workspace: str
    upstreams: Mapping[str, str]


def _validate_url(upstream: Upstream) -> None:
    match = _URL_RE.fullmatch(upstream.url)
    port = match and match["port"]
    if not match or (port is not None and not 1 <= int(port) <= _MAX_PORT):
        raise CommandError(
            f"url of upstream {upstream.name} in {TRUST_FILE_NAME} must have {_URL_RULE}"
        )


def secret_target(upstream: Upstream) -> str:
    return f"{SECRET_DIR_TARGET}/{upstream.name}"


def _validate_header(upstream: Upstream) -> None:
    match upstream.type:
        case BearerType():
            pass
        case CustomType(header=header):
            if not _HEADER_NAME_RE.fullmatch(header) or header.lower() in _RESERVED_HEADER_NAMES:
                raise CommandError(
                    f"header of upstream {upstream.name} in {TRUST_FILE_NAME} must be"
                    f" {_HEADER_NAME_RULE}"
                )
        case _:
            assert_never(upstream.type)


def _validate_secret(upstream: Upstream) -> None:
    # The proxy checks the secret again for each request. This check stops
    # the run at the start, with a message for the user.
    match upstream.type:
        case BearerType():
            pattern, rule = _BEARER_SECRET_RE, _BEARER_SECRET_RULE
        case CustomType():
            pattern, rule = _CUSTOM_SECRET_RE, _CUSTOM_SECRET_RULE
        case _:
            assert_never(upstream.type)
    if not pattern.fullmatch(upstream.read_secret()):
        raise CommandError(
            f"{quote_untrusted_path(upstream.secret_path)} must hold a secret that has {rule}"
        )


def _build_secret_lines(upstream: Upstream) -> list[str]:
    """Returns the lines of the location that put the secret into the request."""
    lines = [f"set $normalbox_upstream_type {upstream.type.type_name};"]
    match upstream.type:
        case BearerType():
            lines.append("proxy_set_header Authorization $normalbox_credential;")
            return lines
        case CustomType(header=header):
            # The header Authorization of the request holds the proxy token,
            # which the upstream must not get. An empty value makes nginx
            # remove the header.
            if header.lower() != "authorization":
                lines.append('proxy_set_header Authorization "";')
            lines.append(f"proxy_set_header {header} $normalbox_credential;")
            return lines
        case _:
            assert_never(upstream.type)


def _build_read_only_lines(upstream: Upstream) -> list[str]:
    if not upstream.read_only:
        return []
    # The lines use if and return, and not limit_except, so that the proxy
    # answers with 405 and the header Allow, which RFC 9110 requires in a 405
    # (section 15.5.6). limit_except does not allow return, and its deny
    # answers with 403, which the box cannot tell from a 403 of the upstream.
    methods = "|".join(_READ_ONLY_METHODS)
    return [
        f"if ($request_method !~ ^(?:{methods})$) {{",
        f'    add_header Allow "{", ".join(_READ_ONLY_METHODS)}" always;',
        f'    return 405 "upstream {upstream.name} is read-only\\n";',
        "}",
    ]


def _build_authorization_lines(*, upstream: Upstream, proxy_tokens: ProxyTokens) -> list[str]:
    """Returns the lines that answer 401 to a request without a token that `upstream` accepts."""
    accepted = [proxy_tokens.workspace]
    if upstream.name in proxy_tokens.upstreams:
        accepted.append(proxy_tokens.upstreams[upstream.name])
    # The condition of `if` of nginx 1.31.10 cannot join 2 comparisons, so
    # each token gets its own `if`, which compares the whole value.
    lines = ['set $normalbox_authorized "";']
    for token in accepted:
        lines += [
            f'if ($http_authorization = "Bearer {token}") {{',
            "    set $normalbox_authorized 1;",
            "}",
        ]
    lines += [
        'if ($normalbox_authorized = "") {',
        '    return 401 "Unauthorized\\n";',
        "}",
    ]
    return lines


def _build_server_block(*, upstream: Upstream, proxy_tokens: ProxyTokens) -> str:
    _validate_url(upstream)
    _validate_header(upstream)
    _validate_secret(upstream)
    authorization = _build_authorization_lines(upstream=upstream, proxy_tokens=proxy_tokens)
    location = [
        # A request with a method that the upstream does not allow gets 405
        # here, so that the proxy does not read the secret for a request
        # that it does not relay.
        *_build_read_only_lines(upstream),
        f"set $normalbox_upstream {upstream.name};",
        f"set $normalbox_secret_file {secret_target(upstream)};",
        *_build_secret_lines(upstream),
        # credential.js throws when it cannot give the secret, and njs 1.0.2
        # of nginx 1.31.10 then leaves the variable empty. The proxy answers
        # with its own error, so that the box does not interpret the 401 of
        # the upstream as a wrong secret.
        'if ($normalbox_credential = "") {',
        f'    return 502 "the proxy cannot read the secret of {upstream.name}\\n";',
        "}",
        f"proxy_pass {upstream.url};",
        "proxy_ssl_server_name on;",
        "proxy_ssl_verify on;",
        f"proxy_ssl_verify_depth {_VERIFY_DEPTH};",
        f"proxy_ssl_trusted_certificate {_CA_CERTIFICATES};",
    ]
    authorization_text = "".join(f"    {line}\n" for line in authorization)
    location_text = "".join(f"        {line}\n" for line in location)
    return (
        "server {\n"
        "    listen 80;\n"
        f"    server_name {upstream.name};\n"
        "\n"
        f"{authorization_text}"
        "\n"
        "    location / {\n"
        f"{location_text}"
        "    }\n"
        "}\n"
    )


def build_config(*, upstreams: Sequence[Upstream], proxy_tokens: ProxyTokens) -> str:
    """Returns the nginx configuration that relays to `upstreams`."""
    servers = [
        _build_server_block(upstream=upstream, proxy_tokens=proxy_tokens) for upstream in upstreams
    ]
    return "\n".join(
        [
            f"js_import credential from {SCRIPT_TARGET};\n"
            "js_set $normalbox_credential credential.header_value;\n"
            f"client_max_body_size {_MAX_REQUEST_BODY};\n"
            f"proxy_read_timeout {_READ_TIMEOUT};\n",
            'server {\n    listen 80 default_server;\n    return 404 "Not Found\\n";\n}\n',
            *servers,
        ]
    )
