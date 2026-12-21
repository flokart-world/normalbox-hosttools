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
checks the header names. `trust.py` gives each URL as an `UpstreamUrl`,
whose host needs no quoting, and the names of the upstreams follow the
rule of entry_names.py, which `trust.py` checks. The proxy tokens come
from `tokens.generate_token`.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import assert_never

from ..errors import CommandError
from ..host_name import HostName
from ..terminal_text import quote_untrusted_path
from ..trust import (
    TRUST_FILE_NAME,
    BearerType,
    CncfDistributionType,
    CustomType,
    Upstream,
    UpstreamAccess,
    UpstreamUrl,
)

CONFIG_TARGET = "/etc/nginx/conf.d/default.conf"
# The scripts of njs. credential.js imports the other modules of the
# directory, which nginx finds through js_path.
SCRIPT_DIR_SOURCE = Path(__file__).parent / "njs"
SCRIPT_DIR_TARGET = "/etc/nginx/njs"
SCRIPT_TARGET = f"{SCRIPT_DIR_TARGET}/credential.js"
SECRET_DIR_TARGET = "/run/secrets"
TLS_DIR_TARGET = "/etc/nginx/tls"
# The nginx.conf of nginx:1.31.10-alpine has no include in the main
# context, where load_module must be.
COMMAND = ("nginx", "-g", "daemon off; load_module modules/ngx_http_js_module.so;")
# nginx 1.31.10 of the image writes its PID file and temporary files there,
# and a process without root cannot write the directories of the image.
WRITABLE_DIRS = ("/run", "/var/cache/nginx")

# A git push over HTTPS sends the whole pack in 1 request.
# TODO: Turn the buffering off for each upstream, as for the type
# cncf-distribution, and remove this limit. The proxy keeps a buffered body
# of a request or of an answer in its tmpfs, which is in the memory of the
# host and has no size limit. This limit applies to 1 request at a time, so
# it does not limit the memory that the requests use together.
_MAX_REQUEST_BODY = "1g"
# An upstream can take longer than the default of 60s to answer a request.
_READ_TIMEOUT = "300s"
# nginx 1.31.10 rejects a certificate that an intermediate CA signs when the
# depth is 1, which is the default.
_VERIFY_DEPTH = 3
# The CA bundle of nginx:1.31.10-alpine.
_CA_CERTIFICATES = "/etc/ssl/certs/ca-certificates.crt"
# An intercepted host is an alias of the proxy in the network of the
# project, so the DNS server of Docker gives the address of the proxy for
# that host. The proxy asks this public server for the address of the
# upstream instead. A server of the type cncf-distribution also asks it for
# the address of the realm, whose host another upstream can intercept.
_PUBLIC_RESOLVER = "8.8.8.8"
_NAME_PORT = 80
_NOT_FOUND_LINE = 'return 404 "Not Found\\n";'

_BEARER_SECRET_RE = re.compile(r"[A-Za-z0-9._~+/-]+=*")
_BEARER_SECRET_RULE = "the form of b64token in RFC 6750"
# The rule is narrower than a field value of RFC 9110 (section 5.5), which
# also allows the space and HTAB between other characters, and the bytes
# from 0x80. This version does not allow them, so that the rule is simple.
_CUSTOM_SECRET_RE = re.compile(r"[\x21-\x7e]+")
_CUSTOM_SECRET_RULE = "only the visible characters of ASCII, without the space"
# The credentials of Basic (RFC 7617), whose user cannot have ':'.
_CNCF_DISTRIBUTION_SECRET_RE = re.compile(r"[\x21-\x39\x3b-\x7e]+:[\x21-\x7e]+")
_CNCF_DISTRIBUTION_SECRET_RULE = (
    "the form <user>:<password>, with only the visible characters of ASCII"
    " and without ':' in the user"
)
_CNCF_DISTRIBUTION_CACHE_ZONE = "normalbox_cncf_distribution"
# A program in the box selects the repositories of the requests, so it can
# make any number of tokens. The zone holds a part of them, and evicts the
# oldest entries when it is full.
_CNCF_DISTRIBUTION_CACHE_SIZE = "1m"
# The timeout of the zone, which applies to the challenges. Each token has
# its own timeout.
_CNCF_DISTRIBUTION_CHALLENGE_TIMEOUT = "1h"
_CNCF_DISTRIBUTION_AUTHORIZATION_URI = "/.normalbox/authorization"
_CNCF_DISTRIBUTION_CHALLENGE_LOCATION = "@normalbox_challenge"
_CNCF_DISTRIBUTION_NO_TOKEN_LOCATION = "@normalbox_no_token"
_CNCF_DISTRIBUTION_AUTHORIZATION_HEADER = "X-Normalbox-Authorization"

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


@dataclass(frozen=True)
class ProxyTokenSet:
    """The proxy tokens of a run.

    An upstream that has a token in `upstreams` accepts that token, and no
    other upstream accepts it. Each upstream also accepts `workspace`,
    unless it has access intercept and shares its host and port with
    another upstream, because the token then cannot select 1 of them. Each
    token must come from `tokens.generate_token`.
    """

    workspace: str
    upstreams: Mapping[str, str]


@dataclass(frozen=True)
class ProxyHostSet:
    """The host names under which the box reaches the upstreams of a run.

    `upstream_names` are the names of the upstreams with access name.
    `intercepted_hosts` are the hosts of the upstreams with access
    intercept, each once.
    """

    upstream_names: tuple[str, ...]
    intercepted_hosts: tuple[HostName, ...]

    def aliases(self) -> list[str]:
        """Returns the host names that the proxy has in the network of the project."""
        return [*self.upstream_names, *(str(host) for host in self.intercepted_hosts)]


def proxy_hosts(upstreams: Sequence[Upstream]) -> ProxyHostSet:
    """Returns the host names under which the box reaches `upstreams`."""
    upstream_names = []
    intercepted_hosts = []
    for upstream in upstreams:
        match upstream.access:
            case UpstreamAccess.NAME:
                upstream_names.append(upstream.name)
            case UpstreamAccess.INTERCEPT:
                intercepted_hosts.append(upstream.url.host)
            case _:
                assert_never(upstream.access)
    return ProxyHostSet(
        upstream_names=tuple(upstream_names),
        intercepted_hosts=tuple(dict.fromkeys(intercepted_hosts)),
    )


def certificate_file_name(host: HostName) -> str:
    """Returns the name of the file of the certificate of `host` in `TLS_DIR_TARGET`."""
    return f"{host}.crt"


def key_file_name(host: HostName) -> str:
    """Returns the name of the file of the private key of `host` in `TLS_DIR_TARGET`."""
    return f"{host}.key"


def _check_hosts(upstreams: Sequence[Upstream]) -> None:
    hosts = proxy_hosts(upstreams)
    for upstream in upstreams:
        # The proxy takes the proxy token of a registry as the password of
        # Basic with any user, so the token cannot select 1 of 2 upstreams
        # that share a server.
        if (
            isinstance(upstream.type, CncfDistributionType)
            and upstream.access is UpstreamAccess.INTERCEPT
            and any(
                other is not upstream
                and other.access is UpstreamAccess.INTERCEPT
                and other.url == upstream.url
                for other in upstreams
            )
        ):
            raise CommandError(
                f"upstream {upstream.name} has the type {CncfDistributionType.type_name},"
                f" so each other upstream of the run must have a host other than"
                f" {upstream.url.host} or a port other than {upstream.url.port}"
            )
        host, port = upstream.url.host, upstream.url.port
        match upstream.access:
            case UpstreamAccess.NAME:
                # The proxy resolves the host of such an upstream with the DNS
                # server of Docker, which would give the address of the proxy.
                if host in hosts.intercepted_hosts:
                    raise CommandError(
                        f"upstream {upstream.name} has access name and the host {host},"
                        " which another upstream of the run intercepts"
                    )
            case UpstreamAccess.INTERCEPT:
                if str(host) in hosts.upstream_names:
                    raise CommandError(
                        f"upstream {upstream.name} intercepts the host {host},"
                        " which is the name of another upstream of the run"
                    )
                if port == _NAME_PORT:
                    raise CommandError(
                        f"upstream {upstream.name} has access intercept, so its url must not"
                        f" have the port {_NAME_PORT}, where the proxy accepts the upstreams"
                        " with access name"
                    )
            case _:
                assert_never(upstream.access)


def secret_target(upstream: Upstream) -> str:
    return f"{SECRET_DIR_TARGET}/{upstream.name}"


def _validate_header(upstream: Upstream) -> None:
    match upstream.type:
        case BearerType() | CncfDistributionType():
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
        case CncfDistributionType():
            pattern, rule = _CNCF_DISTRIBUTION_SECRET_RE, _CNCF_DISTRIBUTION_SECRET_RULE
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


def _build_selection_lines(upstream_name_by_token: Mapping[str, str]) -> list[str]:
    """Returns the lines that select an upstream by the token of the request.

    The lines set `$normalbox_selected` to the name of the upstream that
    `upstream_name_by_token` gives for the token of the request, and answer 401
    when it gives none.
    """
    # The condition of `if` of nginx 1.31.10 cannot join 2 comparisons, so
    # each token gets its own `if`, which compares the whole value.
    lines = ['set $normalbox_selected "";']
    for token, name in upstream_name_by_token.items():
        lines += [
            f'if ($http_authorization = "Bearer {token}") {{',
            f"    set $normalbox_selected {name};",
            "}",
        ]
    lines += [
        'if ($normalbox_selected = "") {',
        '    return 401 "Unauthorized\\n";',
        "}",
    ]
    return lines


# normalbox does not enable IPv6 in the network of the project, so the proxy
# cannot connect to an IPv6 address of the upstream.
_PUBLIC_RESOLVER_LINE = f"resolver {_PUBLIC_RESOLVER} ipv6=off;"

_UPSTREAM_TLS_LINES = (
    "proxy_ssl_server_name on;",
    "proxy_ssl_verify on;",
    f"proxy_ssl_verify_depth {_VERIFY_DEPTH};",
    f"proxy_ssl_trusted_certificate {_CA_CERTIFICATES};",
)


def _build_relay_lines(*, upstream: Upstream, target_lines: Sequence[str]) -> list[str]:
    """Returns the lines of a location that relay a request to `upstream`.

    `target_lines` must set the target of the request with proxy_pass.
    """
    return [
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
        *target_lines,
        *_UPSTREAM_TLS_LINES,
    ]


def _build_block(header: str, lines: Sequence[str]) -> list[str]:
    return [f"{header} {{", *(f"    {line}" if line else "" for line in lines), "}"]


def _build_name_server(*, upstream: Upstream, proxy_tokens: ProxyTokenSet) -> list[str]:
    upstream_name_by_token = {proxy_tokens.workspace: upstream.name}
    if upstream.name in proxy_tokens.upstreams:
        upstream_name_by_token[proxy_tokens.upstreams[upstream.name]] = upstream.name
    relay = _build_relay_lines(upstream=upstream, target_lines=[f"proxy_pass {upstream.url};"])
    return _build_block(
        "server",
        [
            f"listen {_NAME_PORT};",
            f"server_name {upstream.name};",
            "",
            *_build_selection_lines(upstream_name_by_token),
            "",
            *_build_block("location /", relay),
        ],
    )


def _build_intercept_head_lines(url: UpstreamUrl) -> list[str]:
    """Returns the lines of a server that accepts the requests for `url` with TLS."""
    host, port = url.host, url.port
    return [
        f"listen {port} ssl;",
        f"server_name {host};",
        f"ssl_certificate {TLS_DIR_TARGET}/{certificate_file_name(host)};",
        f"ssl_certificate_key {TLS_DIR_TARGET}/{key_file_name(host)};",
        _PUBLIC_RESOLVER_LINE,
    ]


def _build_cncf_distribution_server(
    *, upstream: Upstream, proxy_tokens: ProxyTokenSet
) -> list[str]:
    """Returns the server of `upstream`, which has the type cncf-distribution."""
    match upstream.access:
        case UpstreamAccess.NAME:
            head_lines = [
                f"listen {_NAME_PORT};",
                f"server_name {upstream.name};",
                _PUBLIC_RESOLVER_LINE,
            ]
            # The registry can answer with a Location of its own host, such
            # as the URL of an upload. The box resolves that host to the
            # registry, and not to the proxy, so a client that followed such
            # a URL would bypass the proxy.
            redirect_lines = [f"proxy_redirect {upstream.url}/ http://{upstream.name}/;"]
        case UpstreamAccess.INTERCEPT:
            head_lines = _build_intercept_head_lines(upstream.url)
            redirect_lines = []
        case _:
            assert_never(upstream.access)
    accepted_proxy_tokens = [proxy_tokens.workspace]
    if upstream.name in proxy_tokens.upstreams:
        accepted_proxy_tokens.append(proxy_tokens.upstreams[upstream.name])
    url_line = f"set $normalbox_url {upstream.url};"
    authorization_variable = (
        "$sent_http_" + _CNCF_DISTRIBUTION_AUTHORIZATION_HEADER.lower().replace("-", "_")
    )
    relay = [
        *_build_read_only_lines(upstream),
        f"error_page 401 = {_CNCF_DISTRIBUTION_CHALLENGE_LOCATION};",
        f"error_page 500 = {_CNCF_DISTRIBUTION_NO_TOKEN_LOCATION};",
        f"auth_request {_CNCF_DISTRIBUTION_AUTHORIZATION_URI};",
        f"auth_request_set $normalbox_authorization {authorization_variable};",
        # The proxy replaces Authorization of the box, which holds the proxy
        # token. For a registry that needs no token, the value is empty, and
        # proxy_set_header does not pass a header with an empty value.
        "proxy_set_header Authorization $normalbox_authorization;",
        # The challenge of the registry names the realm. The proxy removes
        # it, so that only the proxy uses the realm.
        "proxy_hide_header WWW-Authenticate;",
        url_line,
        "proxy_pass $normalbox_url;",
        *redirect_lines,
        *_UPSTREAM_TLS_LINES,
    ]
    authorization = [
        "internal;",
        f"set $normalbox_upstream {upstream.name};",
        f"set $normalbox_secret_file {secret_target(upstream)};",
        url_line,
        f'set $normalbox_proxy_tokens "{" ".join(accepted_proxy_tokens)}";',
        f"set $normalbox_cache_zone {_CNCF_DISTRIBUTION_CACHE_ZONE};",
        f"set $normalbox_authorization_header {_CNCF_DISTRIBUTION_AUTHORIZATION_HEADER};",
        f"js_fetch_trusted_certificate {_CA_CERTIFICATES};",
        "js_content credential.authorize_cncf_distribution_request;",
    ]
    return _build_block(
        "server",
        [
            *head_lines,
            # A client can send a layer of an image in 1 request, and a layer
            # can be larger than the limit of the other servers. The limit of
            # the other servers bounds what the proxy keeps in its tmpfs, but
            # this server keeps no body, so the registry limits the size.
            "client_max_body_size 0;",
            # The proxy relays the body of a request while it reads it, and
            # does not keep it in a file of its tmpfs, which is in the memory
            # of the host.
            "proxy_request_buffering off;",
            # The proxy relays the body of an answer, such as a layer that a
            # client pulls, in the same way.
            "proxy_buffering off;",
            # proxy_request_buffering off does not apply to a body in chunks
            # unless the proxy uses HTTP/1.1 or HTTP/2 to the upstream. HTTP/2
            # requires a registry that supports it, because the proxy does
            # not fall back to HTTP/1.1. The default of nginx is HTTP/1.1, and
            # this line keeps the version if a later nginx changes the default.
            "proxy_http_version 1.1;",
            "",
            *_build_block("location /", relay),
            "",
            *_build_block(f"location = {_CNCF_DISTRIBUTION_AUTHORIZATION_URI}", authorization),
            "",
            # XXX: credential.js answers 401 without a challenge, and this
            # location adds it. The documentation of auth_request states that
            # the client gets WWW-Authenticate of the subrequest for 401. But
            # ngx_http_auth_request_module.c of nginx 1.31.11 copies only
            # sr->headers_out.www_authenticate, which a proxied answer and
            # auth_basic set. headersOut of njs 1.0.2 adds WWW-Authenticate
            # to the list of the headers without that field, because
            # headers_out[] of nginx/ngx_http_js_module.c does not have it.
            *_build_block(
                f"location {_CNCF_DISTRIBUTION_CHALLENGE_LOCATION}",
                [
                    "add_header WWW-Authenticate 'Basic realm=\"normalbox\"' always;",
                    'return 401 "Unauthorized\\n";',
                ],
            ),
            "",
            # auth_request takes the status 502 of the subrequest as an error,
            # and answers 500. credential.js answers 502 when it cannot get a
            # token.
            *_build_block(
                f"location {_CNCF_DISTRIBUTION_NO_TOKEN_LOCATION}",
                [f'return 502 "the proxy cannot get a token for upstream {upstream.name}\\n";'],
            ),
        ],
    )


def _build_intercept_server(
    *, url: UpstreamUrl, upstreams: Sequence[Upstream], proxy_tokens: ProxyTokenSet
) -> list[str]:
    """Returns the server of the upstreams in `upstreams` that intercept `url`."""
    sharing_upstreams = [
        upstream
        for upstream in upstreams
        if upstream.access is UpstreamAccess.INTERCEPT and upstream.url == url
    ]
    host, port = url.host, url.port
    upstream_name_by_token = {}
    if len(sharing_upstreams) == 1:
        upstream_name_by_token[proxy_tokens.workspace] = sharing_upstreams[0].name
    for upstream in sharing_upstreams:
        token = proxy_tokens.upstreams.get(upstream.name)
        if token is not None:
            upstream_name_by_token[token] = upstream.name
        elif len(sharing_upstreams) > 1:
            # Without its own token, no request could select the upstream.
            raise CommandError(
                f"upstream {upstream.name} shares the host {host} and the port {port} with"
                " another upstream, so env of config.yaml must give its token with"
                f" 'from: {{proxy_token: {upstream.name}}}'"
            )
    # The documentation of proxy_pass states that nginx resolves the domain
    # name of a value with variables with the resolver. So nginx resolves the
    # host for each request with the resolver, and not once at the start with
    # the DNS server of Docker.
    target_lines = [f"set $normalbox_url {url};", "proxy_pass $normalbox_url;"]
    named_locations = [
        line
        for named_upstream in sharing_upstreams
        for line in [
            "",
            *_build_block(
                f"location @{named_upstream.name}",
                _build_relay_lines(upstream=named_upstream, target_lines=target_lines),
            ),
        ]
    ]
    return _build_block(
        "server",
        [
            *_build_intercept_head_lines(url),
            "",
            *_build_selection_lines(upstream_name_by_token),
            "",
            # The file does not exist, so try_files passes the request to the
            # named location of the selected upstream. nginx 1.31.10 took the
            # name of the named location from the variable.
            *_build_block(
                "location /",
                ["try_files /.normalbox-none @$normalbox_selected;"],
            ),
            *named_locations,
        ],
    )


def _join_lines(lines: Sequence[str]) -> str:
    return "".join(f"{line}\n" for line in lines)


def build_config(*, upstreams: Sequence[Upstream], proxy_tokens: ProxyTokenSet) -> str:
    """Returns the nginx configuration that relays to `upstreams`."""
    for upstream in upstreams:
        _validate_header(upstream)
        _validate_secret(upstream)
    _check_hosts(upstreams)
    static_credential_upstreams = []
    cncf_distribution_upstreams = []
    for upstream in upstreams:
        match upstream.type:
            case BearerType() | CustomType():
                static_credential_upstreams.append(upstream)
            case CncfDistributionType():
                cncf_distribution_upstreams.append(upstream)
            case _:
                assert_never(upstream.type)
    intercepted_urls: dict[UpstreamUrl, None] = {}
    servers = []
    for upstream in static_credential_upstreams:
        match upstream.access:
            case UpstreamAccess.NAME:
                servers.append(_build_name_server(upstream=upstream, proxy_tokens=proxy_tokens))
            case UpstreamAccess.INTERCEPT:
                intercepted_urls[upstream.url] = None
            case _:
                assert_never(upstream.access)
    for url in intercepted_urls:
        servers.append(
            _build_intercept_server(
                url=url, upstreams=static_credential_upstreams, proxy_tokens=proxy_tokens
            )
        )
    for upstream in cncf_distribution_upstreams:
        servers.append(
            _build_cncf_distribution_server(upstream=upstream, proxy_tokens=proxy_tokens)
        )
    # Without a default server, nginx would answer a client that asks for
    # another host with the certificate of the first intercepted host.
    default_servers = [
        [
            f"listen {port} ssl default_server;",
            "ssl_reject_handshake on;",
            _NOT_FOUND_LINE,
        ]
        for port in sorted(
            {
                server_url.port
                for server_url in [
                    *intercepted_urls,
                    *(
                        upstream.url
                        for upstream in cncf_distribution_upstreams
                        if upstream.access is UpstreamAccess.INTERCEPT
                    ),
                ]
            }
        )
    ]
    cache_line = (
        f"js_shared_dict_zone zone={_CNCF_DISTRIBUTION_CACHE_ZONE}:{_CNCF_DISTRIBUTION_CACHE_SIZE}"
        f" type=string timeout={_CNCF_DISTRIBUTION_CHALLENGE_TIMEOUT} evict;\n"
        if cncf_distribution_upstreams
        else ""
    )
    text = "\n".join(
        [
            f"js_path {SCRIPT_DIR_TARGET};\n"
            f"js_import credential from {SCRIPT_TARGET};\n"
            "js_set $normalbox_credential credential.header_value;\n"
            f"{cache_line}"
            f"client_max_body_size {_MAX_REQUEST_BODY};\n"
            f"proxy_read_timeout {_READ_TIMEOUT};\n",
            _join_lines(
                _build_block(
                    "server",
                    [f"listen {_NAME_PORT} default_server;", _NOT_FOUND_LINE],
                )
            ),
            *(_join_lines(_build_block("server", lines)) for lines in default_servers),
            *(_join_lines(server) for server in servers),
        ]
    )
    return text
