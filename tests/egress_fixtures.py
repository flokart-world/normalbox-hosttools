import ipaddress
import os
import unittest
import uuid

from normalbox import egress_image, sidecar_image
from normalbox.docker_client import prepare_docker_client
from tests import TESTS_ROOT
from tests.docker_fixtures import (
    PEER_PORT,
    UDP_PEER_COMMAND,
    inspect_network_field,
    received_payloads,
    run_docker,
    start_container,
)

TEST_DIR = TESTS_ROOT / "egress"
_PYTHON_IMAGE = "python:3-alpine"
_SEND_FRAME_SCRIPT = TEST_DIR / "send_frame.py"
FAKE_IMAGE = "sha256:" + "5" * 64


def addresses(*texts):
    return [ipaddress.ip_address(text) for text in texts]


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to run containers with Docker and the network",
)
class EgressTestCase(unittest.TestCase):
    """Starts a network with a holder of a network namespace and 2 peers."""

    network_options = ()
    address_field = "IPAddress"

    @classmethod
    def setUpClass(cls):
        cls.image = egress_image.build(no_cache=False, docker_client=prepare_docker_client())
        # The image has ncat, with which the peers listen and the tests connect.
        cls.ncat_image = sidecar_image.build(no_cache=False, docker_client=prepare_docker_client())

    def start(self, *command):
        return start_container(
            self, *command, image=self.ncat_image, options=("--network", self.network)
        )

    def setUp(self):
        self.network = f"normalbox-test-{uuid.uuid4().hex[:12]}"
        run_docker("network", "create", *self.network_options, self.network)
        self.addCleanup(run_docker, "network", "rm", self.network, check=False)
        self.holder = self.start("sleep", "inf")
        self.allowed_peer = self.start("ncat", "-lk", str(PEER_PORT), "-c", "echo answer")
        self.allowed_address = ipaddress.ip_address(
            inspect_network_field(self.allowed_peer, field=self.address_field)
        )
        self.other_peer = self.start(*UDP_PEER_COMMAND)
        self.other_address = ipaddress.ip_address(
            inspect_network_field(self.other_peer, field=self.address_field)
        )

    def run_in_namespace(self, *command, options=(), input_text=None, image=None):
        return run_docker(
            "run",
            "--rm",
            "-i",
            "--network",
            f"container:{self.holder}",
            "--user",
            "0:0",
            *options,
            image or self.ncat_image,
            *command,
            check=False,
            input_text=input_text,
        )

    def send_udp(self, payload, *, options=()):
        """Sends `payload` to the other peer from a UDP socket, and returns whether it succeeded."""
        script = f"echo {payload} | ncat -u -w 2 {self.other_address} {PEER_PORT}"
        return self.run_in_namespace("sh", "-c", script, options=options).returncode == 0

    def send_frame(self, payload, *, options=(), script_options=()):
        """Sends `payload` to the other peer from a packet socket, and returns the result."""
        return self.run_in_namespace(
            "python",
            "-",
            f"--destination={self.other_address}",
            f"--destination-mac={inspect_network_field(self.other_peer, field='MacAddress')}",
            f"--source={inspect_network_field(self.holder, field='IPAddress')}",
            f"--port={PEER_PORT}",
            f"--payload={payload}",
            *script_options,
            options=options,
            input_text=_SEND_FRAME_SCRIPT.read_text(),
            image=_PYTHON_IMAGE,
        )

    def payloads_of_the_other_peer(self):
        return received_payloads(self.other_peer)

    def connect(self, host, *, port):
        script = f"ncat -w 10 {host} {port} < /dev/null"
        return self.run_in_namespace("sh", "-c", script).returncode == 0
