"""Runs the `docker` commands of normalbox."""

import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import IO

from .commands import capture_checked, feed_checked, pipe_checked, run_checked
from .errors import CommandError


def _build_command(arguments: Sequence[str]) -> list[str]:
    return ["docker", *arguments]


@dataclass(frozen=True, kw_only=True)
class DockerClient:
    """Runs `docker` with the environment `environment`.

    With None, `docker` runs with the environment of this process. Each
    method takes the arguments of `docker`, without the name of the program.
    Each method raises CommandError when `docker` cannot start, when it
    fails, or when it does not finish within its time limit.
    """

    environment: Mapping[str, str] | None

    def run(
        self,
        arguments: Sequence[str],
        *,
        cwd: str | None = None,
        timeout_in_seconds: float | None = None,
    ) -> None:
        """Runs `docker` with `arguments`, and shows its output to the user."""
        run_checked(
            _build_command(arguments),
            cwd=cwd,
            timeout_in_seconds=timeout_in_seconds,
            env=self.environment,
        )

    def capture(
        self,
        arguments: Sequence[str],
        *,
        cwd: str | None = None,
        timeout_in_seconds: float | None = None,
        input_text: str | None = None,
    ) -> str:
        """Runs `docker` with `arguments`, and returns its standard output.

        Gives `input_text` to `docker` as its standard input, unless it is
        None.
        """
        return capture_checked(
            _build_command(arguments),
            cwd=cwd,
            timeout_in_seconds=timeout_in_seconds,
            env=self.environment,
            input_text=input_text,
        )

    def feed(self, arguments: Sequence[str], *, input_file: IO[bytes]) -> None:
        """Runs `docker` with `arguments` and with the rest of `input_file` as its input."""
        feed_checked(_build_command(arguments), input_file=input_file, env=self.environment)

    def pipe(self, *, source: Sequence[str], sink: Sequence[str], cwd: str | None = None) -> None:
        """Runs `docker` with `source`, and gives its standard output to `docker` with `sink`.

        Shows the rest of the output of the 2 commands to the user.
        """
        pipe_checked(
            source=_build_command(source),
            sink=_build_command(sink),
            cwd=cwd,
            env=self.environment,
        )

    def start_with_pipes(self, arguments: Sequence[str]) -> subprocess.Popen:
        """Starts `docker` with `arguments`, and returns its process.

        `docker` gets a pipe at each of its 3 standard streams. The files of
        the pipes in the returned process have no buffer. `docker` runs in a
        new session, so the terminal does not send it SIGINT or SIGHUP. The
        caller must end the process, and must wait for it.

        Does not wait until `docker` finishes, so this raises CommandError
        only when `docker` cannot start.
        """
        try:
            return subprocess.Popen(
                _build_command(arguments),
                env=self.environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                start_new_session=True,
            )
        except OSError as start_error:
            raise CommandError(f"cannot run 'docker': {start_error}") from None


def create_docker_client() -> DockerClient:
    """Returns a client that runs `docker` with the environment of this process."""
    return DockerClient(environment=None)
