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
    # context. With an empty configuration directory and without DOCKER_HOST,
    # Docker 29.10.1 used the default socket and not that context.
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
        # With a configuration that names no registry and no credential
        # store, Docker 29.10.1 asked the helper docker-credential-pass of
        # PATH for the credentials of the registry of a pulled image. With
        # this entry, it did not run the helper.
        "auths": {_PLACEHOLDER_REGISTRY: {}},
        # The configuration directory of the user can hold the Buildx that
        # the user installed. Docker 29.10.1 found a plugin through this key.
        "cliPluginsExtraDirs": [str(_user_config_dir() / _PLUGINS_DIR_NAME)],
    }
    (config_dir / _CONFIG_FILE_NAME).write_text(json.dumps(config))
    environment = {**os.environ, "DOCKER_CONFIG": str(config_dir), "DOCKER_HOST": host}
    # DOCKER_CONTEXT names a context of the configuration of the user, which
    # the configuration of the builds does not have.
    environment.pop("DOCKER_CONTEXT", None)
    return environment
