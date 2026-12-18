import ipaddress
import json
import os
import unittest
import uuid
from unittest import mock

from normalbox import HOSTTOOLS_ROOT, egress_image
from normalbox.app_gateway import proxy
from normalbox.app_gateway.proxy import rules
from normalbox.docker_client import prepare_docker_client
from normalbox.nftables import DestinationPortTranslation
from tests import TESTS_ROOT
from tests.docker_client_fixtures import TEST_DOCKER_CLIENT
from tests.docker_fixtures import (
    DOCKER_TIMEOUT_IN_SECONDS,
    inspect_network_field,
    run_docker,
    start_container,
)

_PYTHON_IMAGE = "python:3-alpine"
_TEST_DIR = TESTS_ROOT / "app_gateway" / "proxy"
_APP_HOST = "my-ws.localhost"
# A URL that states no port names port 80.
_REQUESTED_APP_PORT = 80
_APP_PORT = 8000
_PEER_PORT = 80
_PROXY_SERVICE = "proxy"
_FORBIDDEN = "HTTP/1.1 403 "
_BAD_GATEWAY = "HTTP/1.1 502 "
_CONNECT_TIMEOUT_IN_SECONDS = 10
# Docker gives a container the first 12 characters of its ID as its host
# name.
_HOST_NAME_LENGTH = 12
# An exit status that Python uses for no error of its own.
_CONNECT_ERROR_EXIT_STATUS = 3


class BuildTest(unittest.TestCase):
    def test_builds_the_image_of_the_proxy_of_the_app_gateway(self):
        with mock.patch.object(proxy.shared_images, "build") as build:
            image_id = proxy.build(no_cache=True, docker_client=TEST_DOCKER_CLIENT)
        self.assertIs(image_id, build.return_value)
        build.assert_called_once_with(
            context=HOSTTOOLS_ROOT / "normalbox" / "app_gateway" / "proxy" / "image",
            tag="normalbox-app-gateway-proxy",
            no_cache=True,
            docker_client=TEST_DOCKER_CLIENT,
        )

    def test_the_command_names_the_configuration_that_the_image_holds(self):
        dockerfile = (proxy._CONTEXT / "Dockerfile").read_text()
        self.assertIn(
            f"COPY squid.conf {proxy.build_compose_service()['command'][-1]}\n", dockerfile
        )

    def test_the_configuration_listens_on_the_port_of_the_module(self):
        configuration = (proxy._CONTEXT / "squid.conf").read_text()
        self.assertIn(f"http_port {proxy.PORT}", configuration.splitlines())


def _build_get_request(target):
    return f"GET {target} HTTP/1.1\r\nHost: from-the-client\r\n\r\n"


def _read_fields(answer):
    """Returns the lines of the header of `answer`, in lower case."""
    return answer.partition("\r\n\r\n")[0].lower().split("\r\n")[1:]


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to run containers with Docker and the network",
)
class ProxyTest(unittest.TestCase):
    """Starts the proxy with its rules of nftables, an app, and a peer at a private address."""

    @classmethod
    def setUpClass(cls):
        cls.proxy_image_id = proxy.build(no_cache=False, docker_client=prepare_docker_client())
        cls.egress_image_id = egress_image.build(
            no_cache=False, docker_client=prepare_docker_client()
        )

    def start_origin(self, *, port, options=()):
        return start_container(
            self,
            "python",
            "-u",
            "-c",
            (_TEST_DIR / "origin.py").read_text(),
            str(port),
            image=_PYTHON_IMAGE,
            options=("--network", self.network, *options),
        )

    def start_proxy(self):
        """Starts the Compose service of the proxy, and returns the ID of its container."""
        document = json.dumps(
            {
                "services": {
                    _PROXY_SERVICE: {**proxy.build_compose_service(), "image": self.proxy_image_id}
                },
                "networks": {"default": {"external": True, "name": self.network}},
            }
        )
        compose_command = ("compose", "-p", self.network, "-f", "-")
        self.addCleanup(
            run_docker, *compose_command, "down", "--timeout", "0", input_text=document, check=False
        )
        run_docker(*compose_command, "up", "-d", input_text=document)
        return run_docker(
            *compose_command, "ps", "-q", _PROXY_SERVICE, input_text=document
        ).stdout.strip()

    def setUp(self):
        self.network = f"normalbox-test-{uuid.uuid4().hex[:12]}"
        run_docker("network", "create", self.network)
        self.addCleanup(run_docker, "network", "rm", self.network, check=False)
        self.app_container = self.start_origin(
            port=_APP_PORT, options=("--network-alias", _APP_HOST)
        )
        self.peer_container = self.start_origin(port=_PEER_PORT)
        self.peer_address = inspect_network_field(self.peer_container, field="IPAddress")
        self.proxy_container = self.start_proxy()
        self.proxy_address = inspect_network_field(self.proxy_container, field="IPAddress")
        rules.load(
            container=self.proxy_container,
            image=self.egress_image_id,
            app_port_translation=DestinationPortTranslation(
                address=ipaddress.IPv4Address(
                    inspect_network_field(self.app_container, field="IPAddress")
                ),
                requested_port=_REQUESTED_APP_PORT,
                target_port=_APP_PORT,
            ),
            docker_client=prepare_docker_client(),
            timeout_in_seconds=DOCKER_TIMEOUT_IN_SECONDS,
        )

    def ask(self, *requests):
        """Returns the answer of the proxy to each of `requests`."""
        result = run_docker(
            "run",
            "--rm",
            "-i",
            "--network",
            self.network,
            _PYTHON_IMAGE,
            "python",
            "-c",
            (_TEST_DIR / "client.py").read_text(),
            self.proxy_address,
            str(proxy.PORT),
            input_text=json.dumps(requests),
        )
        return json.loads(result.stdout)

    def ask_app(self, response_name):
        (answer,) = self.ask(_build_get_request(f"http://{_APP_HOST}/{response_name}"))
        return answer

    def requests_of(self, origin_container):
        return [
            json.loads(line) for line in run_docker("logs", origin_container).stdout.splitlines()
        ]

    def test_connects_port_80_of_the_host_name_of_the_app_to_the_app(self):
        plain_answer, tunnel_answer = self.ask(
            _build_get_request(f"http://{_APP_HOST}/plain?a=1"),
            f"CONNECT {_APP_HOST}:{_REQUESTED_APP_PORT} HTTP/1.1\r\nHost: x\r\n\r\n"
            + _build_get_request("/plain"),
        )
        self.assertTrue(plain_answer.startswith("HTTP/1.1 200 OK\r\n"), plain_answer)
        self.assertTrue(plain_answer.endswith("\r\n\r\nok"))
        self.assertTrue(tunnel_answer.startswith("HTTP/1.1 200 "), tunnel_answer)
        self.assertTrue(tunnel_answer.endswith("\r\n\r\nok"))
        received, received_in_the_tunnel = self.requests_of(self.app_container)
        lines = received.split("\r\n")
        self.assertEqual(lines[0], "GET /plain?a=1 HTTP/1.1")
        # Squid writes Host from the target.
        self.assertIn(f"Host: {_APP_HOST}", lines)
        self.assertTrue([line for line in lines if line.startswith("Via: 1.1 normalbox")], lines)
        self.assertFalse([line for line in lines if line.lower().startswith("x-forwarded-for")])
        self.assertEqual(received_in_the_tunnel, _build_get_request("/plain"))

    def test_tells_its_name_and_not_its_version(self):
        answer, error_page = self.ask(
            _build_get_request(f"http://{_APP_HOST}/plain"),
            _build_get_request(f"http://{self.peer_address}/"),
        )
        (received,) = self.requests_of(self.app_container)
        self.assertTrue(
            [field for field in _read_fields(answer) if field.startswith("via: 1.1 normalbox")],
            answer,
        )
        for text in (answer, error_page, received):
            self.assertNotIn("squid/", text.lower())
            self.assertNotIn(self.proxy_container[:_HOST_NAME_LENGTH], text)

    def test_relays_only_1_request_of_a_connection(self):
        request = _build_get_request(f"http://{_APP_HOST}/plain")
        (answer,) = self.ask(request + request)
        self.assertEqual(answer.count("HTTP/1.1 "), 1, answer)
        self.assertIn("connection: close", _read_fields(answer))
        self.assertEqual(len(self.requests_of(self.app_container)), 1)

    def test_reaches_a_public_address(self):
        plain_answer, tunnel_answer = self.ask(
            _build_get_request("http://example.com/"), "CONNECT example.com:443 HTTP/1.1\r\n\r\n"
        )
        self.assertTrue(plain_answer.startswith("HTTP/1.1 200 "), plain_answer)
        self.assertTrue(tunnel_answer.startswith("HTTP/1.1 200 "), tunnel_answer)

    def test_reaches_no_private_address_other_than_the_app(self):
        answers = self.ask(
            _build_get_request(f"http://{self.peer_address}/"),
            # The DNS server of Docker resolves the ID of a container.
            _build_get_request(f"http://{self.peer_container[:_HOST_NAME_LENGTH]}/"),
            f"CONNECT {self.peer_address}:{_PEER_PORT} HTTP/1.1\r\n\r\n",
            # The other ports of the address of the app are not the app.
            _build_get_request(f"http://{_APP_HOST}:{_REQUESTED_APP_PORT + 1}/"),
        )
        for answer in answers:
            self.assertTrue(answer.startswith("HTTP/1.1 503 "), answer)
        self.assertEqual(self.requests_of(self.peer_container), [])

    def test_refuses_a_url_of_a_scheme_other_than_http(self):
        (answer,) = self.ask(_build_get_request("ftp://example.com/"))
        self.assertTrue(answer.startswith(_FORBIDDEN), answer)

    def test_names_its_own_error_in_a_field_of_the_response(self):
        (answer,) = self.ask(_build_get_request(f"http://{self.peer_address}/"))
        error_fields = [
            field for field in _read_fields(answer) if field.startswith("x-squid-error: ")
        ]
        self.assertEqual(len(error_fields), 1, answer)
        self.assertTrue(error_fields[0].startswith("x-squid-error: err_connect_fail "), answer)

    def test_refuses_a_request_for_itself_and_a_request_of_a_client_that_uses_no_proxy(self):
        loopback, manager, origin_form = self.ask(
            _build_get_request(f"http://127.0.0.1:{proxy.PORT}/"),
            # Squid takes a request for the name of `visible_hostname` and its
            # port as a request for itself.
            _build_get_request(f"http://normalbox:{proxy.PORT}/squid-internal-mgr/info"),
            f"GET / HTTP/1.1\r\nHost: {_APP_HOST}\r\n\r\n",
        )
        self.assertTrue(loopback.startswith(_FORBIDDEN), loopback)
        self.assertTrue(manager.startswith(_FORBIDDEN), manager)
        self.assertTrue(origin_form.startswith("HTTP/1.1 400 "), origin_form)
        self.assertEqual(self.requests_of(self.app_container), [])

    def test_no_program_in_the_namespace_connects_to_the_proxy_on_the_loopback_interface(self):
        # The rules must refuse the connection, and a proxy that does not
        # listen yet refuses it too. So the proxy must answer a request first.
        self.assertTrue(self.ask_app("plain").startswith("HTTP/1.1 200 "))
        # Squid opens such a connection when a request for a loopback address
        # passes the access rules of Squid. The test opens the connection with
        # another program in the namespace, which those access rules do not
        # restrict.
        result = run_docker(
            "run",
            "--rm",
            "--network",
            f"container:{self.proxy_container}",
            _PYTHON_IMAGE,
            "python",
            "-c",
            (_TEST_DIR / "connect_to_loopback.py").read_text(),
            str(proxy.PORT),
            str(_CONNECT_TIMEOUT_IN_SECONDS),
            str(_CONNECT_ERROR_EXIT_STATUS),
            check=False,
        )
        self.assertEqual(result.returncode, _CONNECT_ERROR_EXIT_STATUS, result.stderr)

    def test_forwards_no_challenge_of_a_proxy(self):
        statuses_by_response = {
            "challenge-in-the-reason-phrase": _BAD_GATEWAY,
            "status-407": _FORBIDDEN,
            "challenge-without-the-status": "HTTP/1.1 200 ",
        }
        for response_name, status in statuses_by_response.items():
            with self.subTest(response_name):
                answer = self.ask_app(response_name)
                self.assertTrue(answer.startswith(status), answer)
                self.assertNotIn("proxy-authenticate", answer.lower())

    def test_refuses_a_response_with_a_head_that_is_not_valid(self):
        response_names = (
            "line-that-starts-with-a-carriage-return",
            "line-that-is-not-a-field",
            "nul-in-a-field",
            "content-length-that-is-no-number",
            "2-content-lengths",
            "transfer-coding-other-than-chunked",
        )
        for response_name in response_names:
            with self.subTest(response_name):
                answer = self.ask_app(response_name)
                self.assertTrue(answer.startswith(_BAD_GATEWAY), answer)

    def test_forwards_the_fields_that_follow_a_carriage_return_without_a_line_feed(self):
        answer = self.ask_app("fields-after-an-empty-line-of-a-carriage-return")
        self.assertTrue(answer.startswith("HTTP/1.1 200 "), answer)
        self.assertIn("x-b: b", _read_fields(answer))
        self.assertNotIn("\r\r", answer)

    def test_writes_a_folded_field_in_1_line(self):
        self.assertIn("x-a: a x-b: b", _read_fields(self.ask_app("folded-field")))

    def test_does_not_forward_the_fields_of_the_connection(self):
        fields = _read_fields(self.ask_app("fields-of-the-connection"))
        self.assertIn("connection: close", fields)
        for name in ("x-hop", "keep-alive"):
            self.assertFalse([field for field in fields if field.startswith(f"{name}:")])


if __name__ == "__main__":
    unittest.main()
