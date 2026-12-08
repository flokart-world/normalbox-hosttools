import http.server
import threading
import unittest
import urllib.error
from unittest import mock

from normalbox.features.vscode import serve_web


def _response(status):
    response = mock.Mock()
    response.status = status
    return response


class ServeWebRespondsTest(unittest.TestCase):
    def test_responds_only_when_the_server_is_ready(self):
        cases = {
            "workbench": (_response(200), True),
            "redirect to the workbench": (urllib.error.HTTPError("", 302, "", {}, None), True),
            "server download": (_response(202), False),
            "wrong token": (urllib.error.HTTPError("", 403, "", {}, None), False),
            "no listener": (ConnectionRefusedError(), False),
        }
        for label, (result, expected) in cases.items():
            opener = mock.Mock()
            opener.open.side_effect = [result]
            with (
                self.subTest(label),
                mock.patch.object(serve_web.urllib.request, "build_opener", return_value=opener),
            ):
                self.assertEqual(serve_web.responds(port=47100, token="t"), expected)

    def test_responds_to_a_redirect_without_following_it(self):
        requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/workbench")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.assertTrue(serve_web.responds(port=server.server_address[1], token="t"))
        self.assertEqual(requests, ["/?tkn=t"])


if __name__ == "__main__":
    unittest.main()
