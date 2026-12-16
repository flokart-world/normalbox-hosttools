import http.client
import http.server
import ipaddress
import socket
import threading
import unittest
from io import BufferedReader
from typing import NamedTuple
from unittest import mock

from normalbox import app_gateway
from normalbox.app_endpoint import AppEndpoint
from normalbox.app_gateway import AppGateway
from normalbox.errors import CommandError
from normalbox.event_conjunction import EventConjunction
from tests.connections import WAIT_IN_SECONDS, free_port, open_connection, receive_all

_APP_HOST = "my-ws.localhost"
_RELAY_ERROR_EXPLANATION = "The test gave this explanation."
_POLL_INTERVAL_IN_SECONDS = 0.01
_REQUEST_FOR_APP = f"GET http://{_APP_HOST}/ HTTP/1.1\r\n\r\n".encode()


class _Tunnel(NamedTuple):
    connection: socket.socket
    reader: BufferedReader
    status_line: bytes


class RefusalReporterTest(unittest.TestCase):
    def test_warns_once_of_each_destination_up_to_the_limit(self):
        warnings = []
        reporter = app_gateway._RefusalReporter(warnings.append)
        first = app_gateway._Destination(host="127.0.0.1", port=1)
        second = app_gateway._Destination(host="127.0.0.1", port=2)
        third = app_gateway._Destination(host="10.0.0.1", port=1)
        with mock.patch.object(app_gateway, "_MAX_REFUSAL_WARNINGS", 2):
            for destination in (first, first, second, first, third, third):
                reporter.warn_once(destination)
        self.assertEqual(
            warnings,
            [
                "the app gateway refused a connection of the profile to the port 1 of '127.0.0.1',"
                " which has no public address",
                "the app gateway refused a connection of the profile to the port 2 of '127.0.0.1',"
                " which has no public address",
                "the app gateway warns of no other refused destination in this run",
            ],
        )


class ConnectorTest(unittest.TestCase):
    def setUp(self):
        self.warnings = []
        self.connector = app_gateway._Connector(
            app_destination=app_gateway._Destination(host=_APP_HOST, port=80),
            box_app_socket_address=("172.18.0.2", 8000),
            warn=self.warnings.append,
        )

    def test_tries_each_public_address_of_a_name_and_no_other_address(self):
        connection = mock.Mock()
        resolved = ["10.0.0.1", "93.184.216.34", "127.0.0.1", "2606:4700:4700::1111", "8.8.8.8"]
        with (
            mock.patch.object(app_gateway, "_resolve", return_value=resolved) as resolve,
            mock.patch.object(
                app_gateway.socket,
                "create_connection",
                side_effect=[ConnectionRefusedError("refused"), connection],
            ) as create_connection,
        ):
            connected = self.connector.open_connection(
                app_gateway._Destination(host="public.example", port=8080)
            )
        self.assertIs(connected, connection)
        resolve.assert_called_once_with(host="public.example", port=8080)
        self.assertEqual(
            [call.args[0] for call in create_connection.call_args_list],
            [("93.184.216.34", 8080), ("2606:4700:4700::1111", 8080)],
        )
        self.assertEqual(self.warnings, [])

    def test_connects_the_app_to_its_address_without_the_name_service(self):
        connection = mock.Mock()
        with (
            mock.patch.object(app_gateway, "_resolve") as resolve,
            mock.patch.object(
                app_gateway.socket, "create_connection", return_value=connection
            ) as create_connection,
        ):
            connected = self.connector.open_connection(
                app_gateway._Destination(host=_APP_HOST, port=80)
            )
        self.assertIs(connected, connection)
        resolve.assert_not_called()
        self.assertEqual(create_connection.call_args.args[0], ("172.18.0.2", 8000))

    def test_tells_why_a_connection_to_the_app_fails(self):
        with mock.patch.object(
            app_gateway.socket, "create_connection", side_effect=TimeoutError("timed out")
        ) as create_connection:
            self.assertEqual(
                self.connector.find_app_connect_error(),
                "cannot connect to the app at 172.18.0.2:8000: timed out",
            )
        self.assertEqual(create_connection.call_args.args[0], ("172.18.0.2", 8000))

    def test_finds_no_error_of_a_connection_to_the_app_that_succeeds(self):
        with mock.patch.object(app_gateway.socket, "create_connection") as create_connection:
            self.assertIsNone(self.connector.find_app_connect_error())
        create_connection.return_value.close.assert_called_once_with()

    def test_refuses_and_reports_a_name_without_a_public_address(self):
        with (
            mock.patch.object(app_gateway, "_resolve", return_value=["10.0.0.1", "::1"]),
            mock.patch.object(app_gateway.socket, "create_connection") as create_connection,
            self.assertRaises(app_gateway._RequestError) as raised,
        ):
            self.connector.open_connection(
                app_gateway._Destination(host="rebind.example", port=443)
            )
        self.assertEqual(raised.exception.status, 403)
        create_connection.assert_not_called()
        self.assertEqual(
            self.warnings,
            [
                "the app gateway refused a connection of the profile to the port 443 of"
                " 'rebind.example', which has no public address"
            ],
        )


class _AppHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _answer(self):
        app = self.server.app
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        app.requests.append(
            {
                "line": self.requestline,
                "headers": {name.lower(): value for name, value in self.headers.items()},
                "field_names": [name.lower() for name in self.headers],
                "via": self.headers.get_all("Via"),
                "body": body,
            }
        )
        self.wfile.write(app.response)
        self.wfile.flush()
        if app.close_after_response:
            self.close_connection = True

    do_GET = _answer
    do_HEAD = _answer
    do_POST = _answer

    def log_message(self, *args):
        pass


class _FakeApp:
    """An HTTP server on 127.0.0.1 that records each request and sends a fixed response."""

    def __init__(self, test):
        self.requests = []
        self.response = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
        self.close_after_response = False
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _AppHandler)
        self._server.daemon_threads = True
        self._server.app = self
        self.port = self._server.server_address[1]
        thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": _POLL_INTERVAL_IN_SECONDS},
        )
        thread.start()
        test.addCleanup(thread.join)
        test.addCleanup(self._server.server_close)
        test.addCleanup(self._server.shutdown)


class AppGatewayTest(unittest.TestCase):
    def setUp(self):
        # The close of a gateway waits for the next poll of its server.
        self.enterContext(
            mock.patch.object(
                app_gateway, "_SHUTDOWN_POLL_INTERVAL_IN_SECONDS", _POLL_INTERVAL_IN_SECONDS
            )
        )
        self.app = _FakeApp(self)
        self.warnings = []
        self.port = free_port()
        self.relay_condition = EventConjunction()
        self.gateway = AppGateway(
            endpoint=AppEndpoint(app_host=_APP_HOST, gateway_port=self.port),
            box_app_socket_address=("127.0.0.1", self.app.port),
            relay_condition=self.relay_condition,
            relay_error_explanation=_RELAY_ERROR_EXPLANATION,
            warn=self.warnings.append,
        )
        self.addCleanup(self.gateway.close)

    def request(self, target, *, method, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=WAIT_IN_SECONDS)
        self.addCleanup(connection.close)
        connection.request(method, target, body=body, headers=headers or {})
        response = connection.getresponse()
        return response, response.read()

    def send_raw(self, data):
        connection = open_connection(test=self, port=self.port)
        connection.sendall(data)
        return connection

    def test_relays_a_request_only_after_the_relay_condition_is_set(self):
        event = self.relay_condition.add_event()
        wait = self.relay_condition.wait
        waiting = threading.Event()

        def report_and_wait(*, timeout_in_seconds):
            waiting.set()
            return wait(timeout_in_seconds=timeout_in_seconds)

        with mock.patch.object(self.relay_condition, "wait", side_effect=report_and_wait):
            connection = self.send_raw(_REQUEST_FOR_APP)
            self.assertTrue(waiting.wait(WAIT_IN_SECONDS))
            self.assertEqual(self.app.requests, [])
            event.set()
            self.assertTrue(receive_all(connection).startswith(b"HTTP/1.1 200 "))
        self.assertEqual(self.warnings, [])

    def test_refuses_each_request_and_warns_once_while_the_relay_condition_is_not_met(self):
        self.relay_condition.add_event()
        requests = {
            "to the app": _REQUEST_FOR_APP,
            "to another site": b"CONNECT example.com:443 HTTP/1.1\r\n\r\n",
        }
        with mock.patch.object(
            app_gateway, "_RELAY_CONDITION_TIMEOUT_IN_SECONDS", _POLL_INTERVAL_IN_SECONDS
        ):
            for label, request in requests.items():
                with self.subTest(label):
                    response = receive_all(self.send_raw(request))
                    self.assertTrue(response.startswith(b"HTTP/1.1 503 "))
                    self.assertIn(
                        b"does not start to relay a connection now. "
                        + _RELAY_ERROR_EXPLANATION.encode(),
                        response,
                    )
        self.assertEqual(self.app.requests, [])
        self.assertEqual(len(self.warnings), 1)
        self.assertRegex(
            self.warnings[0],
            "^the app gateway refused a connection of the profile after a wait of .* seconds."
            f" {_RELAY_ERROR_EXPLANATION} ",
        )

    def test_connects_the_host_name_of_the_app_to_the_app(self):
        response, body = self.request(f"http://{_APP_HOST}/path?a=1&b=2", method="GET")
        self.assertEqual((response.status, body), (200, b"ok"))
        (request,) = self.app.requests
        self.assertEqual(request["line"], "GET /path?a=1&b=2 HTTP/1.1")
        # The app gets the name that the window shows, so the app builds
        # its URLs with that name.
        self.assertEqual(request["headers"]["host"], _APP_HOST)

    def test_the_name_of_the_app_matches_without_regard_to_case_and_with_port_80(self):
        for target in ("http://MY-WS.LocalHost/", f"http://{_APP_HOST}:80/"):
            with self.subTest(target):
                self.assertEqual(self.request(target, method="GET")[0].status, 200)

    def test_a_url_without_a_path_asks_for_the_root(self):
        self.request(f"http://{_APP_HOST}?a=1", method="GET")
        self.assertEqual(self.app.requests[0]["line"], "GET /?a=1 HTTP/1.1")

    def test_keeps_an_empty_query(self):
        self.request(f"http://{_APP_HOST}/path?", method="GET")
        self.assertEqual(self.app.requests[0]["line"], "GET /path? HTTP/1.1")

    def test_passes_the_body_of_a_request_on(self):
        self.request(f"http://{_APP_HOST}/save", method="POST", body=b"x" * 200_000)
        (request,) = self.app.requests
        self.assertEqual(request["line"], "POST /save HTTP/1.1")
        self.assertEqual(request["body"], b"x" * 200_000)

    def test_names_the_host_of_the_target_to_the_destination(self):
        cases = {
            f"GET http://{_APP_HOST}/ HTTP/1.1\r\nHost: other.example\r\n\r\n": _APP_HOST,
            f"GET http://{_APP_HOST}/ HTTP/1.1\r\n\r\n": _APP_HOST,
            f"GET http://{_APP_HOST}/ HTTP/1.1\r\nHost: {_APP_HOST}\r\nConnection: Host\r\n\r\n": (
                _APP_HOST
            ),
            f"GET http://user:word@{_APP_HOST}:80/ HTTP/1.1\r\n\r\n": f"{_APP_HOST}:80",
            "GET http://MY-WS.LocalHost/ HTTP/1.1\r\n\r\n": "MY-WS.LocalHost",
        }
        for request, host in cases.items():
            with self.subTest(request):
                self.app.requests.clear()
                receive_all(self.send_raw(request.encode()))
                (received,) = self.app.requests
                self.assertEqual(received["headers"]["host"], host)
                self.assertEqual(received["field_names"].count("host"), 1)

    def test_names_an_ipv6_address_and_a_port_to_the_destination(self):
        # The test has no public address, so the check of the address is
        # replaced.
        with (
            mock.patch.object(app_gateway, "_resolve", return_value=["127.0.0.1"]),
            mock.patch.object(app_gateway, "is_public_address", return_value=True),
        ):
            self.request(f"http://[2001:db8::1]:{self.app.port}/", method="GET")
        self.assertEqual(self.app.requests[0]["headers"]["host"], f"[2001:db8::1]:{self.app.port}")

    def test_tells_the_length_of_the_body_when_the_connection_names_the_field(self):
        head = (
            f"POST http://{_APP_HOST}/save HTTP/1.1\r\nHost: {_APP_HOST}\r\n"
            "Connection: Content-Length\r\nContent-Length: 3\r\n\r\n"
        )
        answer = receive_all(self.send_raw(head.encode() + b"abc"))
        self.assertTrue(answer.startswith(b"HTTP/1.1 200 "))
        (request,) = self.app.requests
        self.assertEqual(request["headers"]["content-length"], "3")
        self.assertEqual(request["body"], b"abc")

    def test_tells_the_length_of_the_body_once(self):
        head = (
            f"POST http://{_APP_HOST}/save HTTP/1.1\r\nHost: {_APP_HOST}\r\n"
            "Content-Length: 3\r\nContent-Length: 3\r\n\r\n"
        )
        receive_all(self.send_raw(head.encode() + b"abc"))
        (request,) = self.app.requests
        self.assertEqual(request["field_names"].count("content-length"), 1)
        self.assertEqual(request["body"], b"abc")

    def test_reads_a_length_with_spaces_and_tabs_at_its_end(self):
        head = (
            f"POST http://{_APP_HOST}/save HTTP/1.1\r\nHost: {_APP_HOST}\r\n"
            "Content-Length: 3 \t\r\n\r\n"
        )
        receive_all(self.send_raw(head.encode() + b"abc"))
        (request,) = self.app.requests
        self.assertEqual(request["headers"]["content-length"], "3")
        self.assertEqual(request["body"], b"abc")

    def test_tells_no_length_for_a_request_that_states_none(self):
        self.request(f"http://{_APP_HOST}/", method="GET")
        self.assertNotIn("content-length", self.app.requests[0]["field_names"])

    def test_does_not_pass_the_fields_of_the_connection_on(self):
        self.request(
            f"http://{_APP_HOST}/",
            method="GET",
            headers={
                "Connection": "keep-alive, X-Hop",
                "X-Hop": "1",
                "Proxy-Connection": "keep-alive",
                "Proxy-Authorization": "Basic eDp5",
                "Cookie": "vscode-tkn=t",
            },
        )
        headers = self.app.requests[0]["headers"]
        self.assertEqual(headers["connection"], "close")
        self.assertEqual(headers["cookie"], "vscode-tkn=t")
        for name in ("x-hop", "proxy-connection", "proxy-authorization"):
            self.assertNotIn(name, headers)

    def test_passes_each_field_of_the_response_on_and_ends_the_connection(self):
        self.app.response = (
            b"HTTP/1.1 302 Found\r\nLocation: /workbench\r\nSet-Cookie: a=1\r\n"
            b"Set-Cookie: b=2\r\nKeep-Alive: timeout=5\r\nContent-Length: 0\r\n\r\n"
        )
        response, body = self.request(f"http://{_APP_HOST}/?tkn=t", method="GET")
        self.assertEqual((response.status, response.reason, body), (302, "Found", b""))
        self.assertEqual(response.getheader("Location"), "/workbench")
        self.assertEqual(response.headers.get_all("Set-Cookie"), ["a=1", "b=2"])
        self.assertEqual(response.getheader("Connection"), "close")
        self.assertIsNone(response.getheader("Keep-Alive"))

    def test_adds_itself_to_the_via_fields_of_a_request_and_of_a_response(self):
        cases = {b"HTTP/1.1": "1.1 normalbox", b"HTTP/1.0": "1.0 normalbox"}
        for version, via_of_response in cases.items():
            with self.subTest(version):
                self.app.requests.clear()
                self.app.close_after_response = True
                self.app.response = (
                    version + b" 200 OK\r\nVia: 1.1 first\r\nContent-Length: 0\r\n\r\n"
                )
                response, _ = self.request(
                    f"http://{_APP_HOST}/", method="GET", headers={"Via": "1.0 before"}
                )
                self.assertEqual(response.headers.get_all("Via"), ["1.1 first", via_of_response])
                (request,) = self.app.requests
                self.assertEqual(request["via"], ["1.0 before", "1.1 normalbox"])

    def test_passes_a_tab_in_a_field_of_the_response_on(self):
        self.app.response = b"HTTP/1.1 200 OK\r\nX-Tab: a\tb\r\nContent-Length: 0\r\n\r\n"
        response, _ = self.request(f"http://{_APP_HOST}/", method="GET")
        self.assertEqual(response.getheader("X-Tab"), "a\tb")

    def test_does_not_pass_the_fields_of_the_connection_of_a_response_on(self):
        self.app.response = (
            b"HTTP/1.1 200 OK\r\nConnection: X-Hop, Content-Length\r\nX-Hop: 1\r\n"
            b"Proxy-Authenticate: Negotiate\r\nContent-Length: 2\r\n\r\nok"
        )
        response, body = self.request(f"http://{_APP_HOST}/", method="GET")
        self.assertEqual((response.status, body), (200, b"ok"))
        self.assertEqual(response.getheader("Content-Length"), "2")
        for name in ("X-Hop", "Proxy-Authenticate"):
            self.assertIsNone(response.getheader(name))

    def test_tells_the_length_of_the_body_of_a_response_once_and_in_digits_alone(self):
        self.app.response = b"HTTP/1.1 200 OK\r\nContent-Length: 2 \r\nContent-Length: 2\r\n\r\nok"
        response, body = self.request(f"http://{_APP_HOST}/", method="GET")
        self.assertEqual(response.headers.get_all("Content-Length"), ["2"])
        self.assertEqual(body, b"ok")

    def test_reads_past_a_response_with_the_status_100(self):
        self.app.response = (
            b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
        )
        response, body = self.request(f"http://{_APP_HOST}/", method="GET")
        self.assertEqual((response.status, body), (200, b"ok"))

    def test_sends_a_body_without_a_length_in_chunks(self):
        cases = {
            "chunked": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n",
            "ended by the connection": b"HTTP/1.1 200 OK\r\n\r\nabcde",
        }
        self.app.close_after_response = True
        for label, app_response in cases.items():
            with self.subTest(label):
                self.app.response = app_response
                response, body = self.request(f"http://{_APP_HOST}/", method="GET")
                self.assertEqual(body, b"abcde")
                self.assertEqual(response.getheader("Transfer-Encoding"), "chunked")
                self.assertIsNone(response.getheader("Content-Length"))

    def test_removes_the_content_length_of_a_response_with_a_transfer_encoding(self):
        self.app.close_after_response = True
        self.app.response = (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Length: 2\r\n\r\n"
            b"5\r\nabcde\r\n0\r\n\r\n"
        )
        response, body = self.request(f"http://{_APP_HOST}/", method="GET")
        self.assertEqual(body, b"abcde")
        self.assertEqual(response.getheader("Transfer-Encoding"), "chunked")
        self.assertIsNone(response.getheader("Content-Length"))

    def test_the_client_finds_a_body_that_the_app_ends_early(self):
        cases = {
            "in a chunk": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nabc",
            "before the last chunk": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"3\r\nabc\r\n",
            "before the length": b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nabc",
        }
        self.app.close_after_response = True
        for label, app_response in cases.items():
            with self.subTest(label):
                self.app.response = app_response
                with self.assertRaises(http.client.IncompleteRead):
                    self.request(f"http://{_APP_HOST}/", method="GET")

    def test_a_response_without_a_body_gets_no_chunks(self):
        for status_line in ("204 No Content", "304 Not Modified"):
            with self.subTest(status_line):
                self.app.response = f"HTTP/1.1 {status_line}\r\n\r\n".encode()
                response, body = self.request(f"http://{_APP_HOST}/", method="GET")
                self.assertIsNone(response.getheader("Transfer-Encoding"))
                self.assertEqual(body, b"")

    def test_refuses_a_client_of_another_version_of_http(self):
        connection = self.send_raw(f"GET http://{_APP_HOST}/ HTTP/1.0\r\n\r\n".encode())
        self.assertTrue(receive_all(connection).startswith(b"HTTP/1.1 505 "))
        self.assertEqual(self.app.requests, [])

    def test_a_head_request_gets_no_body(self):
        self.app.response = b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n"
        response, body = self.request(f"http://{_APP_HOST}/", method="HEAD")
        self.assertEqual(
            (response.status, response.getheader("Content-Length"), body), (200, "5", b"")
        )

    def test_relays_only_1_request_of_a_connection(self):
        first = f"GET http://{_APP_HOST}/first HTTP/1.1\r\nHost: {_APP_HOST}\r\n\r\n"
        second = "GET http://other.example/second HTTP/1.1\r\nHost: other.example\r\n\r\n"
        connection = self.send_raw((first + second).encode())
        answer = receive_all(connection)
        self.assertEqual(answer.count(b"HTTP/1.1 "), 1)
        self.assertTrue(answer.endswith(b"ok"))
        self.assertEqual(
            [request["line"] for request in self.app.requests], ["GET /first HTTP/1.1"]
        )

    def test_refuses_the_request_of_a_client_that_uses_no_proxy(self):
        # The default browser sends this form when a page of the box sends
        # it to the port of the gateway.
        response, body = self.request("/", method="GET", headers={"Host": _APP_HOST})
        self.assertEqual(response.status, 400)
        self.assertIn(b"accepts only the request of a client that uses it as a proxy", body)
        self.assertEqual(self.app.requests, [])

    def test_refuses_a_url_that_is_not_an_http_url(self):
        for target in ("https://example.com/", "ftp://example.com/", "http:///path", "//x/"):
            with self.subTest(target):
                self.assertEqual(self.request(target, method="GET")[0].status, 400)

    def test_refuses_a_target_with_a_control_character_or_a_number_sign(self):
        targets = (
            f"\x01http://{_APP_HOST}/",
            f"http://{_APP_HOST}/a\x01b",
            f"http://{_APP_HOST}/a\x7f",
            f"http://{_APP_HOST}/a#b",
        )
        for target in targets:
            with self.subTest(target):
                answer = receive_all(self.send_raw(f"GET {target} HTTP/1.1\r\n\r\n".encode()))
                self.assertTrue(answer.startswith(b"HTTP/1.1 400 "))
                self.assertIn(b'holds a control character, a space, DEL or "#"', answer)
        self.assertEqual(self.app.requests, [])

    def test_passes_the_characters_that_a_browser_does_not_encode_on(self):
        self.request(f"http://{_APP_HOST}/a|b?c={{d}}^`", method="GET")
        self.assertEqual(self.app.requests[0]["line"], "GET /a|b?c={d}^` HTTP/1.1")

    def test_refuses_an_address_that_is_not_public(self):
        targets = (
            f"http://127.0.0.1:{self.app.port}/",
            f"http://[::1]:{self.app.port}/",
            "http://10.0.0.1/",
            "http://169.254.169.254/latest/meta-data/",
        )
        for target in targets:
            with self.subTest(target):
                self.assertEqual(self.request(target, method="GET")[0].status, 403)
        self.assertEqual(self.app.requests, [])

    def test_refuses_a_name_of_the_loopback_interface(self):
        names = (
            "localhost",
            # The app of another workspace.
            "other-ws.localhost",
            # Only port 80 of the name is the app.
            _APP_HOST,
            # Forms of 127.0.0.1 that a name service can accept.
            "2130706433",
            "0x7f.1",
        )
        # The answer of the name service of the host for these names differs
        # between hosts.
        with mock.patch.object(app_gateway, "_resolve", return_value=["127.0.0.1"]) as resolve:
            for name in names:
                with self.subTest(name):
                    response, _ = self.request(f"http://{name}:{self.app.port}/", method="GET")
                    self.assertEqual(response.status, 403)
                    resolve.assert_called_with(host=name, port=self.app.port)
        self.assertEqual(self.app.requests, [])

    def test_refuses_a_name_that_resolves_only_to_addresses_that_are_not_public(self):
        with mock.patch.object(
            app_gateway, "_resolve", return_value=["10.0.0.1", "127.0.0.1", "::1"]
        ):
            response, body = self.request(f"http://rebind.example:{self.app.port}/", method="GET")
        self.assertEqual(response.status, 403)
        self.assertIn(b"connects only to public addresses, and rebind.example has none", body)
        self.assertEqual(self.app.requests, [])

    def test_connects_a_public_name_to_an_address_that_it_checked(self):
        # The test has no public address, so the check of the address is
        # replaced. The second answer of the name service is the one that
        # an attacker would give after the check.
        resolve = mock.Mock(side_effect=[["127.0.0.1"], ["192.0.2.1"]])
        with (
            mock.patch.object(app_gateway, "_resolve", resolve),
            mock.patch.object(app_gateway, "is_public_address", return_value=True) as is_public,
        ):
            response, body = self.request(f"http://public.example:{self.app.port}/x", method="GET")
        self.assertEqual((response.status, body), (200, b"ok"))
        resolve.assert_called_once_with(host="public.example", port=self.app.port)
        is_public.assert_called_once_with(ipaddress.ip_address("127.0.0.1"))
        self.assertEqual(self.app.requests[0]["headers"]["host"], f"public.example:{self.app.port}")

    def test_reports_a_name_that_cannot_be_resolved_and_a_destination_that_refuses(self):
        with mock.patch.object(app_gateway, "_resolve", side_effect=socket.gaierror("no name")):
            response, body = self.request("http://absent.example/", method="GET")
        self.assertEqual(response.status, 502)
        self.assertIn(b"absent.example cannot be resolved", body)
        closed_port = free_port()
        with (
            mock.patch.object(app_gateway, "_resolve", return_value=["127.0.0.1"]),
            mock.patch.object(app_gateway, "is_public_address", return_value=True),
        ):
            response, body = self.request(f"http://down.example:{closed_port}/", method="GET")
        self.assertEqual(response.status, 502)
        self.assertIn(b"cannot connect to down.example", body)

    def test_reports_a_destination_that_gives_no_response(self):
        self.app.response = b""
        self.app.close_after_response = True
        response, body = self.request(f"http://{_APP_HOST}/", method="GET")
        self.assertEqual(response.status, 502)
        self.assertIn(b"my-ws.localhost gave no response", body)

    def test_reports_a_response_with_a_transfer_coding_other_than_chunked(self):
        self.app.close_after_response = True
        for transfer_encoding in ("gzip", "gzip, chunked"):
            with self.subTest(transfer_encoding):
                self.app.response = (
                    f"HTTP/1.1 200 OK\r\nTransfer-Encoding: {transfer_encoding}\r\n\r\n".encode()
                    + b"5\r\nabcde\r\n0\r\n\r\n"
                )
                response, body = self.request(f"http://{_APP_HOST}/", method="GET")
                self.assertEqual(response.status, 502)
                self.assertIn(b"my-ws.localhost sent a response with a transfer coding", body)

    def assert_refuses_response(self, *, app_response, explanation):
        self.app.response = app_response
        answer = receive_all(self.send_raw(_REQUEST_FOR_APP))
        self.assertTrue(answer.startswith(b"HTTP/1.1 502 "), answer)
        self.assertIn(explanation, answer)
        self.assertNotIn(b"Proxy-Authenticate", answer)
        self.assertNotIn(b"from-app", answer)

    def test_refuses_a_response_with_the_status_of_a_challenge_of_a_proxy(self):
        self.assert_refuses_response(
            app_response=b"HTTP/1.1 407 Proxy Authentication Required\r\n"
            b"Proxy-Authenticate: Negotiate\r\nContent-Length: 8\r\n\r\nfrom-app",
            explanation=b"my-ws.localhost sent a response with the status 407",
        )

    def test_refuses_a_response_with_a_control_character_in_its_reason_phrase(self):
        # http.client of CPython 3.13.5 reads a carriage return without a
        # line feed as a part of the status line. The source of Chromium
        # 158.0.8127.107 ends the status line at that character
        # (`FindStatusLineEnd` in `net/http/http_util.cc`).
        for character in (b"\r", b"\x00", b"\x7f"):
            with self.subTest(character):
                self.assert_refuses_response(
                    app_response=b"HTTP/1.1 200 from-app" + character + b"Proxy-Authenticate: Basic"
                    b' realm="r"\r\nContent-Length: 0\r\n\r\n',
                    explanation=b"a control character in its reason phrase",
                )

    def test_refuses_a_response_with_a_control_character_in_a_field(self):
        cases = {
            "folded with a line break": b"a\r\n Proxy-Authenticate: Basic",
            "folded with a carriage return": b"a\r\tb",
            "folded with a line feed": b"a\n b",
            "NUL": b"a\x00b",
            "DEL": b"a\x7fb",
        }
        for label, value in cases.items():
            with self.subTest(label):
                self.assert_refuses_response(
                    app_response=b"HTTP/1.1 200 OK\r\nX-From-App: " + value + b"\r\n"
                    b"Content-Length: 0\r\n\r\n",
                    explanation=b"sent a response with a header field with a control character",
                )

    def test_refuses_a_response_with_a_line_that_is_not_a_field(self):
        cases = {
            "no colon": b"X-A: from-app\r\nBad Line\r\nContent-Length: 0\r\n",
            "a space in the name": b"Proxy-Authenticate : Basic\r\nContent-Length: 0\r\n",
            "no name": b": from-app\r\nContent-Length: 0\r\n",
            "folded first line": b" X-A: from-app\r\nContent-Length: 0\r\n",
            "From at the start": b"From app\r\nContent-Length: 0\r\n",
            "From in the middle": b"X-A: a\r\nFrom app\r\nContent-Length: 0\r\n",
        }
        for label, lines in cases.items():
            with self.subTest(label):
                self.assert_refuses_response(
                    app_response=b"HTTP/1.1 200 OK\r\n" + lines + b"\r\n",
                    explanation=b"sent a response with a line that is not a header field",
                )

    def test_passes_no_field_after_an_empty_line_that_a_carriage_return_ends(self):
        # FIXME: The gateway must refuse this response. The comment on
        # _UNREAD_LINE_DEFECTS in app_gateway.py states why it does not.
        self.app.response = (
            b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nX-A: a\r\rProxy-Authenticate: Basic\r\n"
            b"X-B: b\r\n\r\n"
        )
        response, _ = self.request(f"http://{_APP_HOST}/", method="GET")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("X-A"), "a")
        for name in ("Proxy-Authenticate", "X-B"):
            self.assertIsNone(response.getheader(name))

    def test_relays_a_message_with_a_content_type_of_multipart_or_message(self):
        # The parser of CPython 3.13.5 records a defect for some of these types.
        content_types = (
            "multipart/form-data; boundary=x",
            "multipart/byteranges; boundary=x",
            "multipart/x-mixed-replace",
            "message/rfc822",
            "message/delivery-status",
        )
        for content_type in content_types:
            with self.subTest(content_type):
                self.app.requests.clear()
                self.app.response = (
                    f"HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\n"
                    "Content-Length: 2\r\nX-Last: 1\r\n\r\nok"
                ).encode()
                response, body = self.request(
                    f"http://{_APP_HOST}/",
                    method="POST",
                    body=b"abc",
                    headers={"Content-Type": content_type, "X-Last": "1"},
                )
                self.assertEqual((response.status, body), (200, b"ok"))
                self.assertEqual(response.getheader("Content-Type"), content_type)
                self.assertEqual(response.getheader("X-Last"), "1")
                (request,) = self.app.requests
                self.assertEqual(request["headers"]["content-type"], content_type)
                self.assertEqual(request["headers"]["x-last"], "1")
                self.assertEqual(request["body"], b"abc")

    def test_refuses_an_interim_response_other_than_100(self):
        for status_line in (b"101 Switching Protocols", b"103 Early Hints"):
            with self.subTest(status_line):
                self.assert_refuses_response(
                    app_response=b"HTTP/1.1 " + status_line + b"\r\nLink: </from-app>\r\n\r\n"
                    b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n",
                    explanation=b"my-ws.localhost sent an interim response",
                )

    def test_refuses_a_response_whose_body_has_no_valid_length(self):
        fields = (
            "Content-Length: x",
            "Content-Length: -1",
            "Content-Length: +1",
            "Content-Length: 1_0",
            "Content-Length: 1, 1",
            "Content-Length: 1\r\nContent-Length: 2",
            f"Content-Length: {'1' * 5000}",
        )
        for field in fields:
            with self.subTest(field):
                self.assert_refuses_response(
                    app_response=f"HTTP/1.1 200 OK\r\n{field}\r\n\r\n".encode(),
                    explanation=b"sent a response with a Content-Length that is not valid",
                )

    def test_refuses_a_request_whose_body_has_no_valid_length(self):
        cases = {
            "Transfer-Encoding: chunked": 501,
            "Content-Length: x": 400,
            "Content-Length: -1": 400,
            "Content-Length: 1\r\nContent-Length: 2": 400,
            f"Content-Length: {'1' * 5000}": 413,
        }
        for field, status in cases.items():
            with self.subTest(field):
                head = f"POST http://{_APP_HOST}/ HTTP/1.1\r\nHost: {_APP_HOST}\r\n{field}\r\n\r\n"
                connection = self.send_raw(head.encode())
                self.assertTrue(receive_all(connection).startswith(f"HTTP/1.1 {status} ".encode()))
        self.assertEqual(self.app.requests, [])

    def test_refuses_a_request_with_a_control_character_in_a_field(self):
        for label, value in {"folded": "a\r\n b", "NUL": "a\x00b"}.items():
            with self.subTest(label):
                head = f"GET http://{_APP_HOST}/ HTTP/1.1\r\nX-A: {value}\r\n\r\n"
                answer = receive_all(self.send_raw(head.encode()))
                self.assertTrue(answer.startswith(b"HTTP/1.1 400 "))
                self.assertIn(b"The request holds a header field with a control character", answer)
        self.assertEqual(self.app.requests, [])

    def test_refuses_a_request_with_a_line_that_is_not_a_field(self):
        # The parser of CPython 3.13.5 reads no line after such a line, so the
        # gateway would send the request without its body.
        head = (
            f"POST http://{_APP_HOST}/ HTTP/1.1\r\nHost: {_APP_HOST}\r\nBad Line\r\n"
            "Content-Length: 3\r\n\r\nabc"
        )
        answer = receive_all(self.send_raw(head.encode()))
        self.assertTrue(answer.startswith(b"HTTP/1.1 400 "))
        self.assertIn(b"The request holds a line that is not a header field", answer)
        self.assertEqual(self.app.requests, [])

    def test_refuses_a_method_that_it_does_not_relay(self):
        self.assertEqual(self.request(f"http://{_APP_HOST}/", method="TRACE")[0].status, 501)

    def open_tunnel(self, authority):
        connection = self.send_raw(
            f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode()
        )
        reader = connection.makefile("rb")
        self.addCleanup(reader.close)
        status_line = reader.readline()
        while reader.readline() not in (b"\r\n", b""):
            pass
        return _Tunnel(connection=connection, reader=reader, status_line=status_line)

    def test_a_tunnel_to_the_app_relays_both_directions_until_both_sides_end(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        self.port = free_port()
        gateway = AppGateway(
            endpoint=AppEndpoint(app_host=_APP_HOST, gateway_port=self.port),
            box_app_socket_address=server.getsockname(),
            relay_condition=self.relay_condition,
            relay_error_explanation=_RELAY_ERROR_EXPLANATION,
            warn=self.warnings.append,
        )
        self.addCleanup(gateway.close)
        tunnel = self.open_tunnel(f"{_APP_HOST}:80")
        connection, reader, status_line = tunnel.connection, tunnel.reader, tunnel.status_line
        self.assertEqual(status_line, b"HTTP/1.1 200 Connection Established\r\n")
        app_side, _ = server.accept()
        self.addCleanup(app_side.close)
        app_side.settimeout(WAIT_IN_SECONDS)
        connection.sendall(b"from the window")
        self.assertEqual(app_side.recv(100), b"from the window")
        app_side.sendall(b"from the app")
        self.assertEqual(reader.read(12), b"from the app")
        # The window ends its side, and the app can still send.
        connection.shutdown(socket.SHUT_WR)
        self.assertEqual(app_side.recv(100), b"")
        app_side.sendall(b"last")
        app_side.close()
        self.assertEqual(reader.read(), b"last")

    def test_a_tunnel_gets_the_bytes_that_arrive_with_the_request(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        with (
            mock.patch.object(app_gateway, "_resolve", return_value=["127.0.0.1"]),
            mock.patch.object(app_gateway, "is_public_address", return_value=True),
        ):
            authority = f"public.example:{server.getsockname()[1]}"
            connection = self.send_raw(
                f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\nearly".encode()
            )
            app_side, _ = server.accept()
        self.addCleanup(app_side.close)
        app_side.settimeout(WAIT_IN_SECONDS)
        self.assertEqual(app_side.recv(100), b"early")
        app_side.close()
        self.assertTrue(receive_all(connection).startswith(b"HTTP/1.1 200 "))

    def test_refuses_a_tunnel_to_a_destination_that_is_not_public(self):
        authorities = (
            f"127.0.0.1:{self.app.port}",
            f"[::1]:{self.app.port}",
            "10.0.0.1:443",
            f"localhost:{self.app.port}",
            f"{_APP_HOST}:{self.app.port}",
        )
        # The answer of the name service of the host for the names differs
        # between hosts.
        with mock.patch.object(app_gateway, "_resolve", return_value=["127.0.0.1"]):
            for authority in authorities:
                with self.subTest(authority):
                    status_line = self.open_tunnel(authority).status_line
                    self.assertEqual(status_line.split()[1], b"403")
        self.assertEqual(self.app.requests, [])

    def test_refuses_a_tunnel_without_a_host_and_a_port(self):
        for authority in (
            "example.com",
            ":443",
            "example.com:x",
            "example.com:443/path",
            "u@h:1",
            "h:1#x",
        ):
            with self.subTest(authority):
                status_line = self.open_tunnel(authority).status_line
                self.assertEqual(status_line.split()[1], b"400")

    def test_a_connection_that_fails_gives_no_warning(self):
        # A client or a destination that ends its connection early raises
        # such an error in the gateway.
        with mock.patch.object(
            app_gateway._GatewayHandler, "_read_content_length", side_effect=BrokenPipeError()
        ):
            # The gateway ends the connection after it handled the error.
            self.assertEqual(receive_all(self.send_raw(_REQUEST_FOR_APP)), b"")
        self.assertEqual(self.warnings, [])

    def test_ends_the_connection_of_a_client_that_ends_its_request_in_the_body(self):
        connection = self.send_raw(
            f"POST http://{_APP_HOST}/ HTTP/1.1\r\nContent-Length: 10\r\n\r\nabc".encode()
        )
        connection.shutdown(socket.SHUT_WR)
        # The destination is not the cause, so the gateway sends no error
        # about it.
        self.assertEqual(receive_all(connection), b"")
        self.assertEqual(self.warnings, [])

    def test_close_frees_the_port(self):
        self.gateway.close()
        socket.create_server(("127.0.0.1", self.port)).close()

    def test_reports_a_port_that_is_in_use(self):
        with self.assertRaisesRegex(
            CommandError, f"^cannot listen on http://127.0.0.1:{self.port}: "
        ):
            AppGateway(
                endpoint=AppEndpoint(app_host=_APP_HOST, gateway_port=self.port),
                box_app_socket_address=("127.0.0.1", self.app.port),
                relay_condition=self.relay_condition,
                relay_error_explanation=_RELAY_ERROR_EXPLANATION,
                warn=self.warnings.append,
            )

    def test_warns_about_a_defect_of_the_gateway(self):
        with mock.patch.object(app_gateway, "_resolve", side_effect=RuntimeError("defect")):
            connection = self.send_raw(b"GET http://public.example/ HTTP/1.1\r\n\r\n")
            self.assertEqual(receive_all(connection), b"")
        self.assertEqual(
            self.warnings, ["the app gateway failed on a connection: RuntimeError('defect')"]
        )


if __name__ == "__main__":
    unittest.main()
