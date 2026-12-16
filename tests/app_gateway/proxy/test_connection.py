import socket
import unittest

from normalbox.app_gateway.proxy import connection
from tests.connections import free_port


class ConnectTest(unittest.TestCase):
    def test_returns_a_connection_to_the_proxy_without_a_timeout(self):
        proxy_listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(proxy_listener.close)
        proxy_socket = connection.connect(proxy_listener.getsockname())
        self.addCleanup(proxy_socket.close)
        self.assertEqual(proxy_socket.getpeername(), proxy_listener.getsockname())
        self.assertIsNone(proxy_socket.gettimeout())

    def test_tells_why_no_connection_opens(self):
        closed_port = free_port()
        with self.assertRaisesRegex(
            connection.ConnectError,
            f"^the proxy of the app gateway at 127.0.0.1:{closed_port} accepts no connection: .+$",
        ):
            connection.connect(("127.0.0.1", closed_port))


if __name__ == "__main__":
    unittest.main()
