"""Gives the environment of the Docker client for the builds of a workspace.

An attacker in the box can write the Dockerfile of the workspace, so the
builds must not use the registry credentials of the user.
"""

import json
import os
from pathlib import Path

from .commands import capture_checked
from .errors import CommandError

_CONTEXT_INSPECT_TIMEOUT_IN_SECONDS = 30
_CONFIG_FILE_NAME = "config.json"
_PLUGINS_DIR_NAME = "cli-plugins"
# The reserved top-level domain .invalid names no registry.
_PLACEHOLDER_REGISTRY = "normalbox.invalid"


def _user_config_dir() -> Path:
    return Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker")


def _resolve_docker_host() -> str:
    # The configuration of the user selects the daemon with its current
    # context, and the configuration of the builds names no context. Without
    # a context and without DOCKER_HOST, docker uses the default socket
    # ("Specify daemon host" in docs/reference/commandline/docker.md of
    # Docker CLI v29.10.1).
    host = capture_checked(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        timeout_in_seconds=_CONTEXT_INSPECT_TIMEOUT_IN_SECONDS,
    ).strip()
    if not host:
        raise CommandError("the current context of Docker names no endpoint")
    return host


def prepare_build_environment(*, config_dir: Path) -> dict[str, str]:
    """Returns the environment of the builds, and writes their configuration to `config_dir`.

    `config_dir` must be an empty directory that only the Unix user of the
    host can write. The caller must keep it until the builds end.
    """
    host = _resolve_docker_host()
    config = {
        # With a configuration that names no credential store, docker uses
        # the helper docker-credential-pass or docker-credential-secretservice
        # of PATH ("Default behavior" in docs/reference/commandline/login.md
        # of Docker CLI v29.10.1). LoadDefaultConfigFile() in
        # cli/config/config.go of that version looks for the helper only when
        # the configuration has no entry in "auths", no credential store and
        # no credential helper. So this entry prevents the use of the helper.
        "auths": {_PLACEHOLDER_REGISTRY: {}},
        # The configuration directory of the user can hold the Buildx that
        # the user installed. docker also looks for a plugin in the
        # directories of this key (getPluginDirs() in
        # cli-plugins/manager/manager.go of Docker CLI v29.10.1).
        "cliPluginsExtraDirs": [str(_user_config_dir() / _PLUGINS_DIR_NAME)],
    }
    (config_dir / _CONFIG_FILE_NAME).write_text(json.dumps(config))
    environment = {**os.environ, "DOCKER_CONFIG": str(config_dir), "DOCKER_HOST": host}
    # DOCKER_CONTEXT names a context of the configuration of the user, which
    # the configuration of the builds does not have.
    environment.pop("DOCKER_CONTEXT", None)
    return environment
