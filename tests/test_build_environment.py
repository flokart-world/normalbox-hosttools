import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox import build_environment
from normalbox.errors import CommandError
from tests.process_results import completed

_HOST = "unix:///run/user/1000/docker.sock"


class BuildEnvironmentTest(unittest.TestCase):
    def setUp(self):
        self.config_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def prepare(self, *, environment, host=_HOST):
        with (
            mock.patch.dict(os.environ, environment, clear=True),
            mock.patch("subprocess.run", return_value=completed(stdout=f"{host}\n")) as run,
        ):
            prepared = build_environment.prepare_build_environment(config_dir=self.config_dir)
        return prepared, run

    def test_the_builds_use_the_given_configuration_directory(self):
        prepared, _ = self.prepare(environment={"HOME": "/home/user", "PATH": "/usr/bin"})
        self.assertEqual(prepared["DOCKER_CONFIG"], str(self.config_dir))
        self.assertEqual(prepared["PATH"], "/usr/bin")

    def test_the_builds_use_the_daemon_of_the_current_context(self):
        prepared, run = self.prepare(
            environment={"HOME": "/home/user", "DOCKER_CONTEXT": "rootless"}
        )
        self.assertEqual(
            run.call_args.args[0],
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        )
        self.assertEqual(prepared["DOCKER_HOST"], _HOST)
        self.assertNotIn("DOCKER_CONTEXT", prepared)

    def test_a_context_without_an_endpoint_stops_the_builds(self):
        with self.assertRaisesRegex(CommandError, "names no endpoint"):
            self.prepare(environment={"HOME": "/home/user"}, host="")

    def read_config(self):
        return json.loads((self.config_dir / "config.json").read_text())

    def test_the_configuration_holds_no_credentials_and_no_credential_store(self):
        self.prepare(environment={"HOME": "/home/user"})
        self.assertEqual(os.listdir(self.config_dir), ["config.json"])
        config = self.read_config()
        self.assertEqual(config["auths"], {"normalbox.invalid": {}})
        self.assertEqual(set(config), {"auths", "cliPluginsExtraDirs"})

    def test_the_configuration_names_the_plugins_dir_of_the_user(self):
        self.prepare(environment={"HOME": "/home/user"})
        self.assertEqual(
            self.read_config()["cliPluginsExtraDirs"], ["/home/user/.docker/cli-plugins"]
        )

    def test_the_plugins_dir_follows_the_docker_config_of_the_user(self):
        self.prepare(environment={"HOME": "/home/user", "DOCKER_CONFIG": "/etc/docker-user"})
        self.assertEqual(
            self.read_config()["cliPluginsExtraDirs"], ["/etc/docker-user/cli-plugins"]
        )
