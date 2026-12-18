import contextlib
import io
import socket
import threading
import unittest
from unittest import mock

from normalbox.app_endpoint import AppEndpoint
from normalbox.app_gateway import relay
from normalbox.errors import CommandError
from normalbox.event_conjunction import EventConjunction
from tests.connections import WAIT_IN_SECONDS, free_port, open_connection, receive_all

_APP_HOST = "my-ws.localhost"
_UNMET_CONDITION_EXPLANATION = "The test gave this explanation."
_SHORT_TIME_IN_SECONDS = 0.01
_REPEATED_FAILURE_NOTE = "The app gateway does not repeat this warning until the failure ends"
_RECEIVE_SIZE_IN_BYTES = 100


class RelayTest(unittest.TestCase):
    def start_relay(self, *, proxy_socket_address):
        started_relay = relay.Relay(
            endpoint=AppEndpoint(app_host=_APP_HOST, gateway_port=self.gateway_port),
            proxy_socket_address=proxy_socket_address,
            condition=self.condition,
            unmet_condition_explanation=_UNMET_CONDITION_EXPLANATION,
            warn=self.warnings.append,
        )
        self.addCleanup(started_relay.close)
        return started_relay

    def setUp(self):
        # The close of a relay waits for the next poll of its server.
        self.enterContext(
            mock.patch.object(relay, "_SHUTDOWN_POLL_INTERVAL_IN_SECONDS", _SHORT_TIME_IN_SECONDS)
        )
        self.proxy_listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.proxy_listener.close)
        self.proxy_listener.settimeout(WAIT_IN_SECONDS)
        self.warnings = []
        self.gateway_port = free_port()
        self.condition = EventConjunction()
        self.relay_under_test = self.start_relay(
            proxy_socket_address=self.proxy_listener.getsockname()
        )

    def connect(self):
        return open_connection(test=self, port=self.gateway_port)

    def accept_at_proxy(self):
        proxy_side, _ = self.proxy_listener.accept()
        self.addCleanup(proxy_side.close)
        proxy_side.settimeout(WAIT_IN_SECONDS)
        return proxy_side

    def test_relays_both_directions_until_both_sides_end(self):
        client_side = self.connect()
        proxy_side = self.accept_at_proxy()
        client_side.sendall(b"from the client")
        self.assertEqual(proxy_side.recv(_RECEIVE_SIZE_IN_BYTES), b"from the client")
        proxy_side.sendall(b"from the proxy")
        self.assertEqual(client_side.recv(_RECEIVE_SIZE_IN_BYTES), b"from the proxy")
        client_side.shutdown(socket.SHUT_WR)
        self.assertEqual(proxy_side.recv(_RECEIVE_SIZE_IN_BYTES), b"")
        proxy_side.sendall(b"last")
        proxy_side.close()
        self.assertEqual(receive_all(client_side), b"last")
        self.assertEqual(self.warnings, [])

    def test_ends_the_connection_of_the_client_when_the_proxy_ends_first(self):
        client_side = self.connect()
        self.accept_at_proxy().close()
        self.assertEqual(receive_all(client_side), b"")

    def test_forwards_the_bytes_without_a_change(self):
        # The relay reads no HTTP of a connection, so it also forwards what is
        # not HTTP.
        data = bytes(range(256)) + b"\r\n\r\nGET / HTTP/1.1\r\n\r\n"
        client_side = self.connect()
        proxy_side = self.accept_at_proxy()
        client_side.sendall(data)
        client_side.shutdown(socket.SHUT_WR)
        self.assertEqual(receive_all(proxy_side), data)

    def test_relays_a_connection_only_after_the_condition_is_set(self):
        condition_event = self.condition.add_event()
        original_wait = self.condition.wait
        wait_started = threading.Event()

        def report_and_wait(*, timeout_in_seconds):
            wait_started.set()
            return original_wait(timeout_in_seconds=timeout_in_seconds)

        with mock.patch.object(self.condition, "wait", side_effect=report_and_wait):
            client_side = self.connect()
            client_side.sendall(b"request")
            self.assertTrue(wait_started.wait(WAIT_IN_SECONDS))
            self.proxy_listener.settimeout(_SHORT_TIME_IN_SECONDS)
            with self.assertRaises(TimeoutError):
                self.proxy_listener.accept()
            self.proxy_listener.settimeout(WAIT_IN_SECONDS)
            condition_event.set()
            self.assertEqual(self.accept_at_proxy().recv(_RECEIVE_SIZE_IN_BYTES), b"request")
        self.assertEqual(self.warnings, [])

    def assert_holds_the_bytes_until_the_condition_is_set(self, *, sender, receiver):
        condition_event = self.condition.add_event()
        original_wait = self.condition.wait
        wait_started = threading.Event()

        def report_and_wait(*, timeout_in_seconds):
            wait_started.set()
            return original_wait(timeout_in_seconds=timeout_in_seconds)

        with mock.patch.object(self.condition, "wait", side_effect=report_and_wait):
            sender.sendall(b"held")
            self.assertTrue(wait_started.wait(WAIT_IN_SECONDS))
            receiver.settimeout(_SHORT_TIME_IN_SECONDS)
            with self.assertRaises(TimeoutError):
                receiver.recv(_RECEIVE_SIZE_IN_BYTES)
            receiver.settimeout(WAIT_IN_SECONDS)
            condition_event.set()
            self.assertEqual(receiver.recv(_RECEIVE_SIZE_IN_BYTES), b"held")
        self.assertEqual(self.warnings, [])

    def test_holds_the_bytes_of_the_client_of_a_connected_connection_until_the_condition_is_set(
        self,
    ):
        client_side = self.connect()
        proxy_side = self.accept_at_proxy()
        self.assert_holds_the_bytes_until_the_condition_is_set(
            sender=client_side, receiver=proxy_side
        )

    def test_holds_the_bytes_of_the_proxy_of_a_connected_connection_until_the_condition_is_set(
        self,
    ):
        client_side = self.connect()
        proxy_side = self.accept_at_proxy()
        self.assert_holds_the_bytes_until_the_condition_is_set(
            sender=proxy_side, receiver=client_side
        )

    def test_closes_a_connected_connection_and_warns_while_the_condition_is_not_met(self):
        client_side = self.connect()
        proxy_side = self.accept_at_proxy()
        self.condition.add_event()
        with mock.patch.object(relay, "_CONDITION_TIMEOUT_IN_SECONDS", _SHORT_TIME_IN_SECONDS):
            client_side.sendall(b"not forwarded")
            self.assertEqual(receive_all(proxy_side), b"")
            self.assertEqual(receive_all(client_side), b"")
        self.assertEqual(len(self.warnings), 1)
        self.assertRegex(
            self.warnings[0],
            "^the app gateway closed a connection of the profile after a wait of .* seconds."
            f" {_UNMET_CONDITION_EXPLANATION} {_REPEATED_FAILURE_NOTE}$",
        )

    def test_closes_each_connection_and_warns_once_while_the_condition_is_not_met(self):
        self.condition.add_event()
        self.proxy_listener.settimeout(_SHORT_TIME_IN_SECONDS)
        with mock.patch.object(relay, "_CONDITION_TIMEOUT_IN_SECONDS", _SHORT_TIME_IN_SECONDS):
            for _ in range(2):
                self.assertEqual(receive_all(self.connect()), b"")
        with self.assertRaises(TimeoutError):
            self.proxy_listener.accept()
        self.assertEqual(len(self.warnings), 1)
        self.assertRegex(
            self.warnings[0],
            "^the app gateway closed a connection of the profile after a wait of .* seconds."
            f" {_UNMET_CONDITION_EXPLANATION} {_REPEATED_FAILURE_NOTE}$",
        )

    def test_warns_again_when_the_condition_is_not_met_after_it_was_met(self):
        condition_event = self.condition.add_event()
        with mock.patch.object(relay, "_CONDITION_TIMEOUT_IN_SECONDS", _SHORT_TIME_IN_SECONDS):
            self.assertEqual(receive_all(self.connect()), b"")
            condition_event.set()
            client_side = self.connect()
            self.accept_at_proxy().close()
            self.assertEqual(receive_all(client_side), b"")
            condition_event.clear()
            self.assertEqual(receive_all(self.connect()), b"")
        self.assertEqual(len(self.warnings), 2)

    def test_closes_each_connection_and_warns_once_while_the_proxy_refuses(self):
        self.relay_under_test.close()
        closed_port = free_port()
        self.start_relay(proxy_socket_address=("127.0.0.1", closed_port))
        for _ in range(2):
            self.assertEqual(receive_all(self.connect()), b"")
        self.assertEqual(len(self.warnings), 1)
        self.assertRegex(
            self.warnings[0],
            f"^the proxy of the app gateway at 127.0.0.1:{closed_port} accepts no connection:"
            f" .+\\. {_REPEATED_FAILURE_NOTE}$",
        )

    def test_warns_again_when_the_proxy_refuses_after_it_accepted(self):
        self.relay_under_test.close()
        proxy_port = free_port()
        self.start_relay(proxy_socket_address=("127.0.0.1", proxy_port))
        self.assertEqual(receive_all(self.connect()), b"")
        with socket.create_server(("127.0.0.1", proxy_port)) as returned_proxy_listener:
            returned_proxy_listener.settimeout(WAIT_IN_SECONDS)
            client_side = self.connect()
            proxy_side, _ = returned_proxy_listener.accept()
            proxy_side.close()
            self.assertEqual(receive_all(client_side), b"")
        self.assertEqual(receive_all(self.connect()), b"")
        self.assertEqual(len(self.warnings), 2)

    def test_close_frees_the_port(self):
        self.relay_under_test.close()
        socket.create_server(("127.0.0.1", self.gateway_port)).close()

    def test_reports_a_port_that_is_in_use(self):
        with self.assertRaisesRegex(
            CommandError, f"^cannot listen on http://127.0.0.1:{self.gateway_port}: "
        ):
            self.start_relay(proxy_socket_address=self.proxy_listener.getsockname())

    def test_warns_about_a_defect_of_the_relay_and_prints_its_traceback(self):
        standard_error = io.StringIO()
        with (
            contextlib.redirect_stderr(standard_error),
            mock.patch.object(self.condition, "wait", side_effect=RuntimeError("defect")),
        ):
            self.assertEqual(receive_all(self.connect()), b"")
        self.assertEqual(
            self.warnings,
            [
                "the app gateway failed on a connection: RuntimeError('defect'). The standard"
                " error stream has the traceback"
            ],
        )
        self.assertIn("Traceback (most recent call last):", standard_error.getvalue())
        self.assertIn("RuntimeError: defect", standard_error.getvalue())


if __name__ == "__main__":
    unittest.main()
