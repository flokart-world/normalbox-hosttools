import http.client
import http.server
import threading
import unittest
from unittest import mock

from normalbox.app_endpoint import AppEndpoint
from normalbox.features.vscode import serve_web
from tests.app_fixtures import ENDPOINT


class ServeWebResponseFailureTest(unittest.TestCase):
    def test_finds_a_failure_unless_the_server_is_ready(self):
        cases = {
            "workbench": (serve_web._StatusLine(200, "OK"), None),
            "redirect to the workbench": (serve_web._StatusLine(302, "Found"), None),
            "server download": (
                serve_web._StatusLine(202, "Accepted"),
                "the response to the request for the app has the status 202 Accepted",
            ),
            "wrong token": (
                serve_web._StatusLine(403, "Forbidden"),
                "the response to the request for the app has the status 403 Forbidden",
            ),
            "refused by the gateway": (
                serve_web._StatusLine(502, "Bad Gateway"),
                "the response to the request for the app has the status 502 Bad Gateway",
            ),
            "no gateway": (
                ConnectionRefusedError(111, "Connection refused"),
                "the request for the app failed with ConnectionRefusedError:"
                " [Errno 111] Connection refused",
            ),
            "an answer that is not HTTP": (
                http.client.BadStatusLine("x"),
                "the request for the app failed with BadStatusLine: x",
            ),
        }
        for label, (result, expected) in cases.items():
            with (
                self.subTest(label),
                mock.patch.object(
                    serve_web, "_get_status_line", side_effect=[result]
                ) as get_status_line,
            ):
                self.assertEqual(
                    serve_web.find_response_failure(endpoint=ENDPOINT, token="t"), expected
                )
                get_status_line.assert_called_once_with(
                    endpoint=ENDPOINT, url="http://my-ws.localhost/?tkn=t"
                )

    def start_gateway_that_answers(self, *, status, request_lines):
        """Returns the endpoint of a server that answers `status` to each request."""

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                request_lines.append(self.requestline)
                self.send_response(status)
                self.send_header("Location", "/workbench")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return AppEndpoint(app_host="my-ws.localhost", gateway_port=server.server_address[1])

    def test_asks_the_gateway_as_a_proxy_without_following_a_redirect(self):
        request_lines = []
        endpoint = self.start_gateway_that_answers(status=302, request_lines=request_lines)
        # The environment of a user often names localhost in this variable.
        # The request for the app must still go to the gateway.
        with mock.patch.dict("os.environ", {"no_proxy": "localhost", "NO_PROXY": "localhost"}):
            self.assertIsNone(serve_web.find_response_failure(endpoint=endpoint, token="t"))
        self.assertEqual(request_lines, ["GET http://my-ws.localhost/?tkn=t HTTP/1.1"])

    def test_the_failure_has_the_status_line_of_the_response(self):
        endpoint = self.start_gateway_that_answers(status=503, request_lines=[])
        self.assertEqual(
            serve_web.find_response_failure(endpoint=endpoint, token="t"),
            "the response to the request for the app has the status 503 Service Unavailable",
        )


if __name__ == "__main__":
    unittest.main()
