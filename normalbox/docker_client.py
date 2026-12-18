"""Runs the `docker` commands of normalbox.

The commands run with a configuration that normalbox writes, because the
configuration that the user of the host keeps for the Docker client can
give a secret to a container. Only the command that reads the daemon of
the current context runs with the configuration of the user.
"""

import json
import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from .commands import capture_checked, feed_checked, pipe_checked, run_checked
from .errors import CommandError
from .files import PRIVATE_FILE_MODE, make_private_directory, write_atomically
from .hosttools_dirs import hosttools_runtime_dir
from .terminal_text import quote_untrusted_path

_CONTEXT_INSPECT_TIMEOUT_IN_SECONDS = 30
# The directory is beside the runtime directories of the workspaces. The
# name of a workspace cannot start with a period.
_CONFIG_DIR_NAME = ".docker"
_CONFIG_FILE_NAME = "config.json"
# The reserved top-level domain .invalid names no registry.
_PLACEHOLDER_REGISTRY = "normalbox.invalid"


def _build_command(arguments: Sequence[str]) -> list[str]:
    return ["docker", *arguments]


@dataclass(frozen=True, kw_only=True)
class DockerClient:
    """Runs `docker` with the environment `environment`.

    Each method takes the arguments of `docker`, without the name of the
    program. Each method raises CommandError when `docker` cannot start,
    when it fails, or when it does not finish within its time limit.
    """

    environment: Mapping[str, str]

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


def _read_host_of_current_context() -> str:
    host = capture_checked(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        timeout_in_seconds=_CONTEXT_INSPECT_TIMEOUT_IN_SECONDS,
    ).strip()
    if not host:
        raise CommandError("the current context of Docker names no endpoint")
    return host


def _require_config_dir() -> Path:
    runtime_dir = hosttools_runtime_dir()
    if runtime_dir is None:
        raise CommandError(
            "XDG_RUNTIME_DIR must hold an absolute path, because the configuration of the"
            " Docker client is written under it"
        )
    return runtime_dir / _CONFIG_DIR_NAME


def _write_configuration(config_dir: Path) -> None:
    config = {
        # With a configuration that names no credential store, docker uses
        # the helper docker-credential-pass or docker-credential-secretservice
        # of PATH ("Default behavior" in docs/reference/commandline/login.md
        # of Docker CLI v29.10.2). LoadDefaultConfigFile() in
        # cli/config/config.go of that version looks for the helper only when
        # the configuration has no entry in "auths", no credential store and
        # no credential helper. So this entry prevents the use of the helper.
        "auths": {_PLACEHOLDER_REGISTRY: {}},
    }
    try:
        make_private_directory(config_dir)
        # Another process of normalbox can read the file at the same time.
        write_atomically(
            json.dumps(config), path=config_dir / _CONFIG_FILE_NAME, mode=PRIVATE_FILE_MODE
        )
    except OSError as write_error:
        raise CommandError(
            "cannot write the configuration of the Docker client in"
            f" {quote_untrusted_path(config_dir)}: {write_error}"
        ) from None


def prepare_docker_client() -> DockerClient:
    """Writes the configuration of normalbox, and returns a client that runs `docker` with it.

    The client uses the daemon of the current context of the user, which
    this function reads with `docker`. Raises CommandError in the following
    cases:

    - The daemon of the current context cannot be read.
    - The Unix user of the host has no runtime directory.
    - The configuration cannot be written.
    """
    host = _read_host_of_current_context()
    # Processes of normalbox can use the directory at the same time, because
    # Docker Buildx, which keeps its state in the directory, takes a file
    # lock for each change of its builders (`Txn` in store/store.go of Docker
    # Buildx v0.39.1).
    config_dir = _require_config_dir()
    _write_configuration(config_dir)
    # The configuration of normalbox names no context. Without a context,
    # docker uses the daemon of DOCKER_HOST ("Specify daemon host" in
    # docs/reference/commandline/docker.md of Docker CLI v29.10.2).
    environment = {**os.environ, "DOCKER_CONFIG": str(config_dir), "DOCKER_HOST": host}
    # DOCKER_CONTEXT names a context of the configuration of the user, which
    # the configuration of normalbox does not have.
    environment.pop("DOCKER_CONTEXT", None)
    return DockerClient(environment=environment)
