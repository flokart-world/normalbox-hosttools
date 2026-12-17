"""A `docker` program for the tests that start a process through a DockerClient."""

import os
import tempfile
import unittest
from pathlib import Path

from normalbox.docker_client import DockerClient

RUN_ARGUMENTS_SCRIPT = 'exec "$@"'


def create_fake_docker_client(test: unittest.TestCase, *, script: str) -> DockerClient:
    """Returns a client whose `docker` is a shell script with the lines `script`.

    The cleanup of `test` removes the script.
    """
    directory = Path(test.enterContext(tempfile.TemporaryDirectory()))
    program = directory / "docker"
    program.write_text(f"#!/bin/sh\n{script}\n")
    program.chmod(0o700)
    return DockerClient(
        environment={**os.environ, "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}"}
    )
