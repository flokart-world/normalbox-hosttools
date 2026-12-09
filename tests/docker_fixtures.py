"""Helpers of the tests that run containers with Docker."""

import subprocess
import unittest
from pathlib import Path

PEER_PORT = 9000
DOCKER_TIMEOUT_IN_SECONDS = 60
SEND_FRAME_SCRIPT = Path(__file__).parent / "send_frame.py"
# A peer with this command prints each UDP payload that it receives.
UDP_PEER_COMMAND = ("ncat", "-u", "-lk", str(PEER_PORT), "--recv-only")


def run_docker(*args, check=True, input_text=None):
    return subprocess.run(
        ["docker", *args], text=True, capture_output=True, check=check, input=input_text
    )


def start_container(test: unittest.TestCase, *command, image, options=()):
    """Starts a container that the cleanup of `test` removes, and returns its ID."""
    container_id = run_docker("run", "-d", "--init", *options, image, *command).stdout.strip()
    test.addCleanup(run_docker, "rm", "-f", container_id, check=False)
    return container_id


def inspect_network_field(container_id, *, field):
    """Returns `field` of the 1 network of the container, such as IPAddress or MacAddress."""
    template = f"{{{{range .NetworkSettings.Networks}}}}{{{{.{field}}}}}{{{{end}}}}"
    return run_docker("inspect", "--format", template, container_id).stdout.strip()


def received_payloads(udp_peer_id):
    return run_docker("logs", udp_peer_id).stdout.split()
