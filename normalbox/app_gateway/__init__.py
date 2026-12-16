"""Relays each connection of the profile of a workspace to its destination.

The gateway is an HTTP proxy on the loopback interface of the host. It
connects the host name of the app to the box, and each other destination only
at a public address. It accepts only the request forms that a client sends to
a proxy.
"""

import contextlib
import functools
import http.client
import ipaddress
import re
import socket
import socketserver
import sys
import threading
from collections.abc import Callable, Sequence
from email import errors as email_errors
from email.message import Message
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple
from urllib.parse import urlsplit

from ..app_endpoint import AppEndpoint
from ..errors import CommandError
from ..event_conjunction import EventConjunction
from ..public_addresses import is_public_address
from ..terminal_text import quote_untrusted_text

_DEFAULT_HTTP_PORT = 80
# A connection that sends no request must release its thread.
_REQUEST_HEAD_TIMEOUT_IN_SECONDS = 60
_CONNECT_TIMEOUT_IN_SECONDS = 30
_RELAY_CONDITION_TIMEOUT_IN_SECONDS = 30
_CHUNK_SIZE_IN_BYTES = 65536
_SHUTDOWN_POLL_INTERVAL_IN_SECONDS = 0.5
# A page of the box chooses the destinations that the gateway refuses, so
# the gateway limits the number of its warnings of such destinations.
_MAX_REFUSAL_WARNINGS = 20
# The statuses of a final response that has no body (RFC 9110, section 6.4.1).
_STATUSES_WITHOUT_BODY = frozenset({HTTPStatus.NO_CONTENT, HTTPStatus.NOT_MODIFIED})
# The header fields that apply to 1 connection and not to the whole path of a
# message (RFC 9110, section 7.6.1), and the fields that a client sends to its
# proxy. The gateway does not pass them on.
_HOP_BY_HOP_FIELDS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


# The control characters, the space, DEL and "#". urlsplit of CPython 3.13.5
# removes a control character and a space at the start of a URL, and a tab
# and a line break at any place. It takes "#" as the start of a fragment,
# which a target does not have. A recipient should not correct a target and
# then process the request (RFC 9112, section 3.2).
#
# The grammar of a URI (RFC 3986) excludes more characters, and the gateway
# accepts them. A browser sends some of them without encoding, such as "|"
# and "{" in a query (WHATWG, "URL", "query percent-encode set").
_REFUSED_TARGET_CHARACTER_PATTERN = re.compile(r"[\x00-\x20\x7f#]")
# The control characters other than the tab. The grammar of a field value
# (RFC 9110, section 5.5) and the grammar of a reason phrase (RFC 9112,
# section 4) exclude them.
_CONTROL_CHARACTER_PATTERN = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
# The defects that the parser of CPython 3.13.5 records for a line of a
# header that it does not read as a field. The parser records other defects
# for a valid header, such as a header with a Content-Type of multipart.
#
# FIXME: Read the lines of a header in the gateway, and refuse each line that
# is not a field. The gateway reads a header with http.client and http.server,
# which are not made for a proxy. Their parser records no defect for some of
# these lines, such as an empty line that a carriage return ends. The gateway
# then passes the header on without the fields after that line.
_UNREAD_LINE_DEFECTS = (
    email_errors.FirstHeaderLineIsContinuationDefect,
    email_errors.InvalidHeaderDefect,
    email_errors.MisplacedEnvelopeHeaderDefect,
    email_errors.MissingHeaderBodySeparatorDefect,
)


class _ClientEndedRequest(Exception):
    """Raised when the client ended its request before the end of the body."""


class _InvalidContentLength(Exception):
    """Raised for Content-Length fields that do not state 1 number."""


class _UnreadableContentLength(Exception):
    """Raised for a Content-Length of more digits than the gateway reads."""


class _RequestError(Exception):
    """Raised for a request that the gateway answers with an error."""

    def __init__(self, *, status: HTTPStatus, explanation: str) -> None:
        super().__init__(explanation)
        self.status = status
        self.explanation = explanation


def _resolve(*, host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [socket_address[0] for *_, socket_address in infos]


class _Destination(NamedTuple):
    host: str
    port: int


class _HttpUrl(NamedTuple):
    destination: _Destination
    authority_without_userinfo: str
    origin_form: str


class _ForwardedRequest(NamedTuple):
    destination: _Destination
    # The target that the gateway sends to the destination, in the origin-form.
    target: str
    fields: list[tuple[str, str]]
    content_length: int | None


class _ForwardedResponse(NamedTuple):
    status: int
    reason: str
    fields: list[tuple[str, str]]
    is_chunked: bool


def _describe_header_defect(header: Message) -> str | None:
    """Returns a noun phrase that names the defect of `header`, or None when it has none.

    `header` is what the parser of CPython made from the header of a message.
    """
    # The parser of CPython 3.13.5 drops a line that it does not read as a
    # field, and it reads no line after some of these lines. The gateway
    # would then pass a header on without the fields of those lines.
    if header.get_unixfrom() is not None or any(
        isinstance(defect, _UNREAD_LINE_DEFECTS) for defect in header.defects
    ):
        return "a line that is not a header field"
    # The parser keeps a line break of a folded field, and such a value would
    # add a line to the head that the gateway writes. A recipient must also
    # refuse or replace NUL in a value (RFC 9110, section 5.5).
    if any(_CONTROL_CHARACTER_PATTERN.search(value) for value in header.values()):
        return "a header field with a control character"
    return None


def _parse_content_length(header: Message) -> int | None:
    """Returns the length that Content-Length of `header` states, or None when it states none.

    Raises _InvalidContentLength when the fields of that name state more
    than 1 value, or a value that is not a sequence of ASCII digits. Raises
    _UnreadableContentLength when the value has more digits than `int` reads.
    """
    # The parser of CPython 3.13.5 keeps the spaces and the tabs at the end
    # of a value, and they are not a part of the value (RFC 9110, section
    # 5.5).
    values = {value.strip(" \t") for value in header.get_all("Content-Length", [])}
    if not values:
        return None
    digits = values.pop()
    if values or not (digits.isascii() and digits.isdigit()):
        raise _InvalidContentLength()
    try:
        return int(digits)
    except ValueError:
        # int refuses a text of more digits than the limit of
        # sys.get_int_max_str_digits.
        raise _UnreadableContentLength() from None


def _build_via_field(received_version: str) -> tuple[str, str]:
    """Returns the Via field of the gateway (RFC 9110, section 7.6.3).

    `received_version` is the HTTP version of the message that the gateway
    received, such as "1.1".
    """
    return ("Via", f"{received_version} normalbox")


def _select_end_to_end_fields(
    header: Message, *, written_fields: Sequence[tuple[str, str]]
) -> list[tuple[str, str]]:
    """Returns the fields of `header` without those that the gateway replaces.

    The gateway replaces the fields that apply to 1 connection, and the
    fields of the names of `written_fields`, which it writes itself.
    """
    named_by_connection = {
        name.strip().lower()
        for value in header.get_all("Connection", [])
        for name in value.split(",")
    }
    # A field that the gateway writes is in the message also when Connection
    # names the received field of the same name.
    removed_field_names = (
        _HOP_BY_HOP_FIELDS | named_by_connection | {name.lower() for name, _ in written_fields}
    )
    return [
        (name, value) for name, value in header.items() if name.lower() not in removed_field_names
    ]


def _check_target_characters(target: str) -> None:
    if _REFUSED_TARGET_CHARACTER_PATTERN.search(target):
        raise _RequestError(
            status=HTTPStatus.BAD_REQUEST,
            explanation='The target of the request holds a control character, a space, DEL or "#".',
        )


def _parse_authority(authority: str) -> _Destination:
    """Returns the destination that the target `authority` of a CONNECT request names."""
    error = _RequestError(
        status=HTTPStatus.BAD_REQUEST, explanation="The target of CONNECT must be host:port."
    )
    _check_target_characters(authority)
    try:
        parts = urlsplit(f"//{authority}")
        port = parts.port
    except ValueError:
        raise error from None
    if not parts.hostname or port is None or parts.path or parts.query or parts.username:
        raise error
    return _Destination(host=parts.hostname, port=port)


def _parse_http_url(url: str) -> _HttpUrl:
    """Returns the parts of the `http` URL `url`, which is the target of a request.

    Raises _RequestError when `url` is not an `http` URL with a host.
    """
    error = _RequestError(
        status=HTTPStatus.BAD_REQUEST,
        explanation=(
            "The app gateway of normalbox is a proxy, and accepts only the request of a client"
            " that uses it as a proxy."
        ),
    )
    _check_target_characters(url)
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise error from None
    # A client that uses the gateway as a web server sends only a path. The
    # gateway must refuse such a client, so that it does not reach the app.
    if parts.scheme != "http" or not parts.hostname:
        raise error
    has_query = "?" in url
    return _HttpUrl(
        destination=_Destination(
            host=parts.hostname, port=_DEFAULT_HTTP_PORT if port is None else port
        ),
        authority_without_userinfo=parts.netloc.rpartition("@")[2],
        # An empty query differs from no query (RFC 3986, section 6.2.3),
        # and urlsplit gives an empty string for both.
        origin_form=(parts.path or "/") + (f"?{parts.query}" if has_query else ""),
    )


def _relay(*, source_read: Callable[[int], bytes], receiver: socket.socket) -> None:
    """Sends what `source_read` returns to `receiver` until the source ends, then ends sending."""
    with contextlib.suppress(OSError):
        while chunk := source_read(_CHUNK_SIZE_IN_BYTES):
            receiver.sendall(chunk)
    with contextlib.suppress(OSError):
        receiver.shutdown(socket.SHUT_WR)


class _RefusalReporter:
    """Warns of each destination that the gateway refuses, once and up to a limit."""

    def __init__(self, warn: Callable[[str], None]) -> None:
        self._warn = warn
        self._lock = threading.Lock()
        self._reported: set[_Destination] = set()

    def warn_once(self, destination: _Destination) -> None:
        with self._lock:
            if destination in self._reported or len(self._reported) == _MAX_REFUSAL_WARNINGS:
                return
            self._reported.add(destination)
            is_last = len(self._reported) == _MAX_REFUSAL_WARNINGS
        self._warn(
            f"the app gateway refused a connection of the profile to the port {destination.port} of"
            f" {quote_untrusted_text(destination.host)}, which has no public address"
        )
        if is_last:
            self._warn("the app gateway warns of no other refused destination in this run")


class _OneTimeWarning:
    """A warning that is given at most once. Any thread can call `give`."""

    def __init__(self, *, warn: Callable[[str], None], text: str) -> None:
        self._warn = warn
        self._text = text
        self._lock = threading.Lock()
        self._is_given = False

    def give(self) -> None:
        with self._lock:
            if self._is_given:
                return
            self._is_given = True
        self._warn(self._text)


class _Connector:
    """Connects to the destinations that the gateway accepts."""

    def __init__(
        self,
        *,
        app_destination: _Destination,
        box_app_socket_address: tuple[str, int],
        warn: Callable[[str], None],
    ) -> None:
        """Creates a connector that connects `app_destination` to `box_app_socket_address`.

        `app_destination` is what a client names for the app.
        """
        self._app_destination = app_destination
        self._box_app_socket_address = box_app_socket_address
        self._refusal_reporter = _RefusalReporter(warn)

    def find_app_connect_error(self) -> str | None:
        try:
            socket.create_connection(
                self._box_app_socket_address, timeout=_CONNECT_TIMEOUT_IN_SECONDS
            ).close()
        except OSError as connect_error:
            ip_address, port = self._box_app_socket_address
            return f"cannot connect to the app at {ip_address}:{port}: {connect_error}"
        return None

    def open_connection(self, destination: _Destination) -> socket.socket:
        """Returns a connection to `destination`.

        Raises _RequestError when the gateway refuses `destination`, or when
        no connection can be made.
        """
        host, port = destination
        if destination == self._app_destination:
            socket_addresses = [self._box_app_socket_address]
        else:
            try:
                ip_addresses = _resolve(host=host, port=port)
            except (OSError, UnicodeError) as resolve_error:
                raise _RequestError(
                    status=HTTPStatus.BAD_GATEWAY,
                    explanation=f"{host} cannot be resolved: {resolve_error}",
                ) from None
            # The gateway connects to an address that it checked, and does
            # not resolve the name again. So the destination cannot change
            # between the check and the connection.
            socket_addresses = [
                (ip_address, port)
                for ip_address in ip_addresses
                if is_public_address(ipaddress.ip_address(ip_address))
            ]
            if not socket_addresses:
                self._refusal_reporter.warn_once(destination)
                raise _RequestError(
                    status=HTTPStatus.FORBIDDEN,
                    explanation=(
                        "The app gateway of normalbox connects only to public addresses, and"
                        f" {host} has none."
                    ),
                )
        connect_error: OSError | None = None
        for socket_address in socket_addresses:
            try:
                return socket.create_connection(socket_address, timeout=_CONNECT_TIMEOUT_IN_SECONDS)
            except OSError as attempt_error:
                connect_error = attempt_error
        raise _RequestError(
            status=HTTPStatus.BAD_GATEWAY, explanation=f"cannot connect to {host}: {connect_error}"
        )


class _GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = _REQUEST_HEAD_TIMEOUT_IN_SECONDS

    def __init__(
        self,
        request: socket.socket,
        client_address: tuple[str, int],
        server: socketserver.BaseServer,
        *,
        connector: _Connector,
        relay_condition: EventConjunction,
        relay_error_explanation: str,
        relay_error_warning: _OneTimeWarning,
    ) -> None:
        # The constructor of the base class handles the request, so the
        # fields must exist before it runs.
        self._connector = connector
        self._relay_condition = relay_condition
        self._relay_error_explanation = relay_error_explanation
        self._relay_error_warning = relay_error_warning
        super().__init__(request, client_address, server)

    def version_string(self) -> str:
        return "normalbox"

    def log_message(self, format: str, *args: object) -> None:
        # The gateway reports only through its warnings, and a line for each
        # request would hide them.
        pass

    def _wait_for_relay_condition(self) -> None:
        """Waits until the relay condition is set.

        Raises _RequestError when the wait ends and the relay condition is
        still not set.
        """
        if not self._relay_condition.wait(timeout_in_seconds=_RELAY_CONDITION_TIMEOUT_IN_SECONDS):
            self._relay_error_warning.give()
            raise _RequestError(
                status=HTTPStatus.SERVICE_UNAVAILABLE,
                explanation=(
                    "The app gateway of normalbox does not start to relay a connection now."
                    f" {self._relay_error_explanation}"
                ),
            )

    def _run_after_relay_condition_or_send_error(self, handle_request: Callable[[], None]) -> None:
        """Waits for the relay condition and runs `handle_request`.

        Sends the _RequestError that either of them raises to the client.
        """
        # The gateway relays 1 request on each connection. Otherwise it
        # would have to find the end of each response, and a next request of
        # the client could name another destination.
        self.close_connection = True
        try:
            self._wait_for_relay_condition()
            handle_request()
        except _ClientEndedRequest:
            pass
        except _RequestError as request_error:
            with contextlib.suppress(OSError):
                self.send_error(request_error.status, explain=request_error.explanation)

    def _tunnel(self) -> None:
        with self._connector.open_connection(_parse_authority(self.path)) as destination_socket:
            self.send_response(HTTPStatus.OK, "Connection Established")
            self.end_headers()
            # A tunnel can stay idle for an unlimited time.
            self.connection.settimeout(None)
            destination_socket.settimeout(None)
            # The client can send bytes of the tunnel together with the
            # request, and they are in the buffer of rfile.
            to_destination = threading.Thread(
                target=_relay,
                kwargs={"source_read": self.rfile.read1, "receiver": destination_socket},
                daemon=True,
            )
            to_destination.start()
            _relay(source_read=destination_socket.recv, receiver=self.connection)
            # The thread reads the client until the client ends its side.
            # The end of the destination must also end the thread.
            with contextlib.suppress(OSError):
                self.connection.shutdown(socket.SHUT_RD)
            to_destination.join()

    def _read_content_length(self) -> int | None:
        """Returns the length of the body of the request, or None when the request states none."""
        if self.headers.get("Transfer-Encoding") is not None:
            raise _RequestError(
                status=HTTPStatus.NOT_IMPLEMENTED,
                explanation="The gateway accepts no request with Transfer-Encoding.",
            )
        try:
            return _parse_content_length(self.headers)
        except _InvalidContentLength:
            raise _RequestError(
                status=HTTPStatus.BAD_REQUEST, explanation="Content-Length is not valid."
            ) from None
        except _UnreadableContentLength:
            raise _RequestError(
                status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                explanation="Content-Length has more digits than the gateway reads.",
            ) from None

    def _read_forwarded_request(self) -> _ForwardedRequest:
        """Returns the request that the gateway sends for the request of the client."""
        url = _parse_http_url(self.path)
        header_defect = _describe_header_defect(self.headers)
        if header_defect is not None:
            raise _RequestError(
                status=HTTPStatus.BAD_REQUEST,
                explanation=f"The request holds {header_defect}.",
            )
        content_length = self._read_content_length()
        written_fields = [
            # A proxy must write Host from the target (RFC 9112, section
            # 3.2.2).
            ("Host", url.authority_without_userinfo),
            *([] if content_length is None else [("Content-Length", str(content_length))]),
        ]
        return _ForwardedRequest(
            destination=url.destination,
            target=url.origin_form,
            fields=[
                *written_fields,
                *_select_end_to_end_fields(self.headers, written_fields=written_fields),
                _build_via_field(self.request_version.removeprefix("HTTP/")),
                ("Connection", "close"),
            ],
            content_length=content_length,
        )

    def _send_request(
        self, *, destination_socket: socket.socket, forwarded_request: _ForwardedRequest
    ) -> None:
        head = "\r\n".join(
            [
                f"{self.command} {forwarded_request.target} HTTP/1.1",
                *(f"{name}: {value}" for name, value in forwarded_request.fields),
            ]
        )
        destination_socket.sendall(f"{head}\r\n\r\n".encode("iso-8859-1"))
        if forwarded_request.content_length is None:
            return
        remaining = forwarded_request.content_length
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, _CHUNK_SIZE_IN_BYTES))
            if not chunk:
                raise _ClientEndedRequest()
            destination_socket.sendall(chunk)
            remaining -= len(chunk)

    def _read_forwarded_response(
        self, *, destination_response: http.client.HTTPResponse, host: str
    ) -> _ForwardedResponse:
        """Returns the response that the gateway sends for `destination_response` of `host`.

        Raises _RequestError when the gateway does not relay `destination_response`.
        """

        def bad_gateway_error(sent: str) -> _RequestError:
            return _RequestError(status=HTTPStatus.BAD_GATEWAY, explanation=f"{host} sent {sent}.")

        # http.client of CPython 3.13.5 gives an interim response other than
        # 100 as the response of the request, and gives no way to read the
        # next one.
        if destination_response.status < HTTPStatus.OK:
            raise bad_gateway_error("an interim response, which the gateway does not relay")
        # Only a proxy sends this status, and the gateway is the only proxy
        # of its client.
        if destination_response.status == HTTPStatus.PROXY_AUTHENTICATION_REQUIRED:
            raise bad_gateway_error("a response with the status 407, which only a proxy sends")
        # HTTPResponse.begin of CPython 3.13.5 ends the status line only at a
        # line feed.
        if _CONTROL_CHARACTER_PATTERN.search(destination_response.reason):
            raise bad_gateway_error("a response with a control character in its reason phrase")
        header_defect = _describe_header_defect(destination_response.headers)
        if header_defect is not None:
            raise bad_gateway_error(f"a response with {header_defect}")
        transfer_encoding = destination_response.getheader("Transfer-Encoding")
        # HTTPResponse.begin of CPython 3.13.5 decodes a body only when the
        # value of Transfer-Encoding is "chunked". The gateway removes
        # Transfer-Encoding, so the client of the gateway could not decode a
        # body with any other coding.
        if transfer_encoding is not None and transfer_encoding.lower() != "chunked":
            raise bad_gateway_error(
                "a response with a transfer coding that the gateway does not decode"
            )
        if transfer_encoding is None:
            # A proxy must answer 502 to a response with a Content-Length
            # that is not valid (RFC 9112, section 6.3).
            try:
                content_length = _parse_content_length(destination_response.headers)
            except (_InvalidContentLength, _UnreadableContentLength):
                raise bad_gateway_error(
                    "a response with a Content-Length that is not valid"
                ) from None
        else:
            content_length = None
        has_body = (
            self.command != "HEAD" and destination_response.status not in _STATUSES_WITHOUT_BODY
        )
        # http.client decodes a chunked body. The gateway sends a body
        # without Content-Length in chunks again. Without the last chunk,
        # the client could not tell a body that the destination ended early
        # from a complete body.
        is_chunked = has_body and content_length is None
        written_fields = [
            *([] if content_length is None else [("Content-Length", str(content_length))]),
            *([("Transfer-Encoding", "chunked")] if is_chunked else []),
        ]
        end_to_end_fields = _select_end_to_end_fields(
            destination_response.headers, written_fields=written_fields
        )
        # Transfer-Encoding overrides Content-Length, and a proxy must remove
        # such a Content-Length (RFC 9112, section 6.3).
        passed_fields = [
            (name, value)
            for name, value in end_to_end_fields
            if transfer_encoding is None or name.lower() != "content-length"
        ]
        return _ForwardedResponse(
            status=destination_response.status,
            reason=destination_response.reason,
            fields=[
                *passed_fields,
                *written_fields,
                # http.client of CPython 3.13.5 gives the version as 10 or 11.
                _build_via_field(f"1.{destination_response.version % 10}"),
                ("Connection", "close"),
            ],
            is_chunked=is_chunked,
        )

    def _send_response(
        self,
        *,
        destination_response: http.client.HTTPResponse,
        forwarded_response: _ForwardedResponse,
    ) -> None:
        head = "\r\n".join(
            [
                f"HTTP/1.1 {forwarded_response.status} {forwarded_response.reason}",
                *(f"{name}: {value}" for name, value in forwarded_response.fields),
            ]
        )
        self.wfile.write(f"{head}\r\n\r\n".encode("iso-8859-1"))
        is_chunked = forwarded_response.is_chunked
        while chunk := destination_response.read1(_CHUNK_SIZE_IN_BYTES):
            self.wfile.write(b"%x\r\n%b\r\n" % (len(chunk), chunk) if is_chunked else chunk)
        if is_chunked:
            self.wfile.write(b"0\r\n\r\n")

    def _forward(self) -> None:
        # The gateway sends a body of an unknown length in chunks, and only
        # a client of HTTP/1.1 reads chunks.
        if self.request_version != "HTTP/1.1":
            raise _RequestError(
                status=HTTPStatus.HTTP_VERSION_NOT_SUPPORTED,
                explanation="The gateway accepts only HTTP/1.1.",
            )
        forwarded_request = self._read_forwarded_request()
        with self._connector.open_connection(forwarded_request.destination) as destination_socket:
            # A response can stay idle for an unlimited time, such as a
            # stream of events.
            self.connection.settimeout(None)
            destination_socket.settimeout(None)
            destination_response = http.client.HTTPResponse(destination_socket, method=self.command)
            with destination_response:
                try:
                    self._send_request(
                        destination_socket=destination_socket,
                        forwarded_request=forwarded_request,
                    )
                    destination_response.begin()
                except (OSError, http.client.HTTPException) as destination_error:
                    raise _RequestError(
                        status=HTTPStatus.BAD_GATEWAY,
                        explanation=f"{forwarded_request.destination.host} gave no response:"
                        f" {destination_error!r}",
                    ) from None
                forwarded_response = self._read_forwarded_response(
                    destination_response=destination_response,
                    host=forwarded_request.destination.host,
                )
                # The client already has a part of the response. It finds
                # the failure, because the connection ends before the client
                # has the number of bytes of Content-Length, or before the
                # last chunk.
                with contextlib.suppress(OSError, http.client.HTTPException):
                    self._send_response(
                        destination_response=destination_response,
                        forwarded_response=forwarded_response,
                    )

    def _tunnel_or_send_error(self) -> None:
        self._run_after_relay_condition_or_send_error(self._tunnel)

    def _forward_or_send_error(self) -> None:
        self._run_after_relay_condition_or_send_error(self._forward)

    do_CONNECT = _tunnel_or_send_error
    do_GET = _forward_or_send_error
    do_HEAD = _forward_or_send_error
    do_POST = _forward_or_send_error
    do_PUT = _forward_or_send_error
    do_DELETE = _forward_or_send_error
    do_PATCH = _forward_or_send_error
    do_OPTIONS = _forward_or_send_error


class _GatewayServer(ThreadingHTTPServer):
    def __init__(
        self,
        *,
        socket_address: tuple[str, int],
        connector: _Connector,
        relay_condition: EventConjunction,
        relay_error_explanation: str,
        warn: Callable[[str], None],
    ) -> None:
        self._warn = warn
        super().__init__(
            socket_address,
            functools.partial(
                _GatewayHandler,
                connector=connector,
                relay_condition=relay_condition,
                relay_error_explanation=relay_error_explanation,
                relay_error_warning=_OneTimeWarning(
                    warn=warn,
                    text=(
                        "the app gateway refused a connection of the profile after a wait of"
                        f" {_RELAY_CONDITION_TIMEOUT_IN_SECONDS} seconds."
                        f" {relay_error_explanation} The app gateway warns of this only once in"
                        " this run"
                    ),
                ),
            ),
        )

    def handle_error(self, request: object, client_address: object) -> None:
        # A client or a destination that ends its connection early is not a
        # problem of the workspace. Any other exception is a defect of the
        # gateway.
        unexpected_error = sys.exception()
        if not isinstance(unexpected_error, OSError):
            self._warn(f"the app gateway failed on a connection: {unexpected_error!r}")


class AppGateway:
    """The app gateway of 1 run of a workspace."""

    def __init__(
        self,
        *,
        endpoint: AppEndpoint,
        box_app_socket_address: tuple[str, int],
        relay_condition: EventConjunction,
        relay_error_explanation: str,
        warn: Callable[[str], None],
    ) -> None:
        """Starts to answer on the address of the gateway of `endpoint`.

        The gateway connects a request for the app at `endpoint` to
        `box_app_socket_address`, which is an address and a port of the box.
        Each request first waits until `relay_condition` is set. The gateway
        relays the request only when `relay_condition` is set at the end of
        the wait. Otherwise it shows `relay_error_explanation` to the user.
        `warn` receives the defects of the gateway and what it refuses, and
        must be callable from any thread.
        """
        self.endpoint = endpoint
        self._connector = _Connector(
            # The URL of the app names no port.
            app_destination=_Destination(host=endpoint.app_host, port=_DEFAULT_HTTP_PORT),
            box_app_socket_address=box_app_socket_address,
            warn=warn,
        )
        try:
            self._server = _GatewayServer(
                socket_address=endpoint.gateway_socket_address,
                connector=self._connector,
                relay_condition=relay_condition,
                relay_error_explanation=relay_error_explanation,
                warn=warn,
            )
        except OSError as listen_error:
            raise CommandError(f"cannot listen on {endpoint.gateway_url}: {listen_error}") from None
        threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": _SHUTDOWN_POLL_INTERVAL_IN_SECONDS},
            daemon=True,
        ).start()

    def find_app_connect_error(self) -> str | None:
        """Tries a connection to the app, and returns why it failed, or None when it succeeded."""
        return self._connector.find_app_connect_error()

    def close(self) -> None:
        """Stops accepting connections.

        The connections that the gateway relays end when the process exits,
        or when the client or the destination ends them.
        """
        self._server.shutdown()
        self._server.server_close()
