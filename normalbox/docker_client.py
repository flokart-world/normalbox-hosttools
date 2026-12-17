"""Runs the `docker` commands of normalbox."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import IO

from .commands import capture_checked, feed_checked, pipe_checked, run_checked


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
    ) -> str:
        """Runs `docker` with `arguments`, and returns its standard output."""
        return capture_checked(
            _build_command(arguments),
            cwd=cwd,
            timeout_in_seconds=timeout_in_seconds,
            env=self.environment,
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


def create_docker_client() -> DockerClient:
    """Returns a client that runs `docker` with the environment of this process."""
    return DockerClient(environment=None)
