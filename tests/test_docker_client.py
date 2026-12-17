import io
import os
import tempfile
import unittest
from unittest import mock

from normalbox import docker_client
from normalbox.docker_client import DockerClient
from normalbox.errors import CommandError
from tests.fake_docker import RUN_ARGUMENTS_SCRIPT, create_fake_docker_client
from tests.process_results import completed

_ENVIRONMENT = {"DOCKER_CONFIG": "/config"}


class DockerClientTest(unittest.TestCase):
    def test_runs_docker_with_the_arguments_and_the_environment(self):
        client = DockerClient(environment=_ENVIRONMENT)
        with mock.patch("subprocess.run", return_value=completed()) as run:
            client.run(["pull", "image"], cwd="/", timeout_in_seconds=5)
        self.assertEqual(run.call_args.args[0], ["docker", "pull", "image"])
        self.assertEqual(run.call_args.kwargs["env"], _ENVIRONMENT)
        self.assertEqual(run.call_args.kwargs["cwd"], "/")
        self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_captures_the_output_of_docker(self):
        client = DockerClient(environment=_ENVIRONMENT)
        with mock.patch("subprocess.run", return_value=completed(stdout="id\n")) as run:
            output = client.capture(["ps", "-q"], cwd="/", timeout_in_seconds=5, input_text="input")
        self.assertEqual(output, "id\n")
        self.assertEqual(run.call_args.kwargs["input"], "input")
        self.assertEqual(run.call_args.args[0], ["docker", "ps", "-q"])
        self.assertEqual(run.call_args.kwargs["env"], _ENVIRONMENT)
        self.assertEqual(run.call_args.kwargs["cwd"], "/")
        self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_feeds_docker_the_given_file(self):
        client = DockerClient(environment=_ENVIRONMENT)
        with (
            tempfile.TemporaryFile() as input_file,
            mock.patch("subprocess.run", return_value=completed()) as run,
        ):
            client.feed(["cp", "-", "container:/"], input_file=input_file)
            self.assertIs(run.call_args.kwargs["stdin"], input_file)
        self.assertEqual(run.call_args.args[0], ["docker", "cp", "-", "container:/"])
        self.assertEqual(run.call_args.kwargs["env"], _ENVIRONMENT)

    def test_pipes_the_output_of_docker_to_docker(self):
        client = DockerClient(environment=_ENVIRONMENT)
        with mock.patch.object(docker_client, "pipe_checked") as pipe_checked:
            client.pipe(source=["save", "image"], sink=["load"], cwd="/")
        pipe_checked.assert_called_once_with(
            source=["docker", "save", "image"], sink=["docker", "load"], cwd="/", env=_ENVIRONMENT
        )

    def start_with_pipes(self, arguments):
        client = create_fake_docker_client(self, script=RUN_ARGUMENTS_SCRIPT)
        process = client.start_with_pipes(arguments)
        self.enterContext(process)
        self.addCleanup(process.kill)
        return process

    def test_a_started_docker_has_a_pipe_at_each_standard_stream(self):
        process = self.start_with_pipes(["sh", "-c", "cat; echo error >&2"])
        process.stdin.write(b"input")
        process.stdin.close()
        self.assertEqual(process.stdout.read(), b"input")
        self.assertEqual(process.stderr.read(), b"error\n")
        self.assertEqual(process.wait(), 0)

    def test_the_pipes_of_a_started_docker_have_no_buffer(self):
        process = self.start_with_pipes(["cat"])
        for pipe in (process.stdin, process.stdout, process.stderr):
            self.assertIsInstance(pipe, io.FileIO)

    def test_a_started_docker_runs_in_a_session_of_its_own(self):
        process = self.start_with_pipes(["cat"])
        self.assertEqual(os.getsid(process.pid), process.pid)

    def test_a_start_reports_a_docker_that_cannot_start(self):
        empty_dir = self.enterContext(tempfile.TemporaryDirectory())
        client = DockerClient(environment={"PATH": empty_dir})
        with self.assertRaisesRegex(CommandError, "^cannot run 'docker': "):
            client.start_with_pipes(["ps"])

    def test_without_an_environment_docker_gets_the_environment_of_the_process(self):
        client = DockerClient(environment=None)
        with mock.patch("subprocess.run", return_value=completed()) as run:
            client.run(["pull", "image"])
        self.assertIsNone(run.call_args.kwargs["env"])


if __name__ == "__main__":
    unittest.main()
