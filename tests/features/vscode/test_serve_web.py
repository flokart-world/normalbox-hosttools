import http.client
import http.server
import threading
import unittest
from unittest import mock

from normalbox.app_endpoint import AppEndpoint
from normalbox.features.vscode import serve_web
from tests.app_fixtures import ENDPOINT


class ServeWebRespondsTest(unittest.TestCase):
    def test_responds_only_when_the_server_is_ready(self):
        cases = {
            "workbench": (200, True),
            "redirect to the workbench": (302, True),
            "server download": (202, False),
            "wrong token": (403, False),
            "refused by the gateway": (502, False),
            "no gateway": (ConnectionRefusedError(), False),
            "an answer that is not HTTP": (http.client.BadStatusLine("x"), False),
        }
        for label, (result, expected) in cases.items():
            with (
                self.subTest(label),
                mock.patch.object(serve_web, "_get_status", side_effect=[result]) as get_status,
            ):
                self.assertEqual(serve_web.responds(endpoint=ENDPOINT, token="t"), expected)
                get_status.assert_called_once_with(
                    endpoint=ENDPOINT, url="http://my-ws.localhost/?tkn=t"
                )

    def test_asks_the_gateway_as_a_proxy_without_following_a_redirect(self):
        request_lines = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                request_lines.append(self.requestline)
                self.send_response(302)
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
        endpoint = AppEndpoint(app_host="my-ws.localhost", gateway_port=server.server_address[1])
        # The environment of a user often names localhost in this variable.
        # The request for the app must still go to the gateway.
        with mock.patch.dict("os.environ", {"no_proxy": "localhost", "NO_PROXY": "localhost"}):
            self.assertTrue(serve_web.responds(endpoint=endpoint, token="t"))
        self.assertEqual(request_lines, ["GET http://my-ws.localhost/?tkn=t HTTP/1.1"])


if __name__ == "__main__":
    unittest.main()
