"""Runs the builds of a workspace on a builder that only this workspace uses.

An attacker in the box can write the Dockerfile of the workspace. The
builder is a BuildKit that runs in a container. So a build is isolated from
the network namespace and the images of the daemon of Docker, and from the
cache mounts of the builds of the other workspaces.
"""

from collections.abc import Mapping
from contextlib import suppress

from .commands import UNWRITABLE_CWD, capture_checked, run_checked
from .errors import CommandError
from .images import IMAGE_TARGET, BakeFile
from .log import warn
from .workspace import Workspace

_DRIVER = "docker-container"
# The limit of each command that neither builds nor starts the builder.
_COMMAND_TIMEOUT_IN_SECONDS = 300


def _builder_name(ws: Workspace) -> str:
    return ws.project


def _register(ws: Workspace, *, environment: Mapping[str, str]) -> None:
    # Buildx v0.39.1 did not start the container at this command. It
    # started the container when a later command needed it.
    capture_checked(
        ["docker", "buildx", "create", "--name", _builder_name(ws), "--driver", _DRIVER],
        env=environment,
        timeout_in_seconds=_COMMAND_TIMEOUT_IN_SECONDS,
    )


def _remove_registered(ws: Workspace, *, keep_state: bool, environment: Mapping[str, str]) -> None:
    capture_checked(
        [
            "docker",
            "buildx",
            "rm",
            *(["--keep-state"] if keep_state else []),
            _builder_name(ws),
        ],
        env=environment,
        timeout_in_seconds=_COMMAND_TIMEOUT_IN_SECONDS,
    )


def remove_builder(ws: Workspace, *, environment: Mapping[str, str]) -> None:
    """Removes the container of the builder of `ws`, and keeps the state of the builder.

    The state holds the cache of the builds. Succeeds when no container
    exists. `environment` must have a configuration directory that does not
    record the builder.
    """
    # Buildx v0.39.1 removed only a builder that the configuration
    # directory recorded, and it found the container by the name of the
    # builder.
    _register(ws, environment=environment)
    _remove_registered(ws, keep_state=True, environment=environment)


def _discard_state(ws: Workspace, *, environment: Mapping[str, str]) -> None:
    """Removes the state of the builder of `ws`.

    `environment` must have a configuration directory that records the
    builder.
    """
    # Buildx v0.39.1 removed the state only together with a container that
    # existed, so the container is started first. The start can pull the
    # image of BuildKit, so it has no time limit.
    capture_checked(
        ["docker", "buildx", "inspect", "--bootstrap", _builder_name(ws)], env=environment
    )
    _remove_registered(ws, keep_state=False, environment=environment)


def _remove_after_failure(ws: Workspace, *, environment: Mapping[str, str]) -> None:
    try:
        # The command that failed can be the one that removed the record of
        # the builder.
        with suppress(CommandError):
            _register(ws, environment=environment)
        _remove_registered(ws, keep_state=True, environment=environment)
    except CommandError as removal_error:
        # The error of the build is the one that the user must see.
        warn(f"cannot remove the builder: {removal_error}")


def _bake_command(ws: Workspace, *, bake_file: BakeFile) -> list[str]:
    return [
        "docker",
        "buildx",
        "bake",
        "--builder",
        _builder_name(ws),
        # Buildx v0.39.1 refused a context outside the working directory
        # without this permission.
        *(f"--allow=fs.read={directory}" for directory in bake_file.context_dirs),
        "-f",
        str(bake_file.path),
        IMAGE_TARGET,
    ]


def build_image(
    ws: Workspace,
    *,
    bake_file: BakeFile,
    discard_state: bool,
    environment: Mapping[str, str],
) -> None:
    """Builds the image of the container of `ws` on the builder of `ws`.

    The container of the builder is privileged, so the call tries to
    remove it before it returns or raises. When the removal fails, the
    container can stay. The call then raises the error of the removal, or
    warns when it already raises another error. The state of the builder
    holds the layer cache and the cache mounts of the earlier builds. With
    `discard_state`, the build starts without that state.

    `environment` must have a configuration directory that does not record
    the builder.
    """
    _register(ws, environment=environment)
    try:
        if discard_state:
            _discard_state(ws, environment=environment)
            _register(ws, environment=environment)
        run_checked(_bake_command(ws, bake_file=bake_file), cwd=UNWRITABLE_CWD, env=environment)
    except BaseException:
        _remove_after_failure(ws, environment=environment)
        raise
    _remove_registered(ws, keep_state=True, environment=environment)
