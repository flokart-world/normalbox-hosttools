import os
import stat
from dataclasses import dataclass
from pathlib import Path

from ..commands import capture_checked, run_checked
from ..errors import CommandError
from ..parsing import MappingReader, parse_path
from ..realm import Realm
from .base import (
    BindMount,
    Cleanup,
    CleanupSpec,
    ContainerContribution,
    ContainerRecipe,
    EnvHandle,
    EnvReservation,
    GlobalScopedFeature,
    RecipeSpec,
    UnscopedFeature,
)

_NAME = "dind"
_TARGET = "/run/dind"
_DOCKER_HOST_VAR = "DOCKER_HOST"
_SOCKET_NAME = "docker.sock"


@dataclass(frozen=True)
class DindGlobalConfiguration:
    # The directory on the host that holds 1 directory of dind for each
    # workspace, with the name of the workspace.
    root: Path


def _parse_global_configuration(value: object, *, context: str) -> DindGlobalConfiguration:
    with MappingReader(context=context, value=value) as reader:
        return DindGlobalConfiguration(root=reader.required(key="root", parse=parse_path))


def _find_dind_dir(*, configuration: DindGlobalConfiguration | None, workspace_name: str) -> Path:
    """Returns the directory of the dind of the workspace `workspace_name`.

    `configuration` is the configuration of dind in the global scope.
    Raises CommandError when `configuration` is None.
    """
    if configuration is None:
        raise CommandError(
            f"workspace {workspace_name} has the feature {_NAME}, but the global scope has no"
            f" configuration of {_NAME}"
        )
    return configuration.root / workspace_name


class DindContainerRecipe(ContainerRecipe):
    """The mount of the directory of the dind of the workspace, with DOCKER_HOST."""

    def __init__(
        self, *, configuration: DindGlobalConfiguration | None, docker_host_handle: EnvHandle
    ) -> None:
        self._configuration = configuration
        self._docker_host_handle = docker_host_handle

    def contribute(self, spec: RecipeSpec) -> ContainerContribution:
        """Returns the mount of the directory of the dind at /run/dind, and DOCKER_HOST.

        Raises CommandError when the global scope has no configuration of
        dind, or when the directory of the dind of the workspace does not
        exist.
        """
        dind_dir = _find_dind_dir(
            configuration=self._configuration, workspace_name=spec.workspace_name
        )
        if not dind_dir.is_dir():
            raise CommandError(
                f"{dind_dir} does not exist. Start the dind of workspace"
                f" {spec.workspace_name} on the host first."
            )
        return ContainerContribution(
            env={self._docker_host_handle: f"unix://{_TARGET}/{_SOCKET_NAME}"},
            bind_mounts=(BindMount(source=dind_dir, target=_TARGET),),
        )


def stop_dind_containers(
    *,
    configuration: DindGlobalConfiguration | None,
    workspace_name: str,
    timeout_in_seconds: float,
) -> None:
    """Stops every container on the dind of the workspace `workspace_name`.

    `configuration` is the configuration of dind in the global scope, which
    gives the directory of the dind. Raises CommandError in the following
    cases:
    - `configuration` is None.
    - The socket of the dind cannot be opened, or is not a socket.
    - Docker fails, or does not finish in `timeout_in_seconds` seconds.
    """
    dind_socket = (
        _find_dind_dir(configuration=configuration, workspace_name=workspace_name) / _SOCKET_NAME
    )
    # The AI can remove the socket from the box, where the directory is
    # mounted, or through its own dind. A missing socket therefore does not
    # show that dind has stopped, so the hint also names a restart, which
    # creates the socket again.
    hint = f"Start the dind of workspace {workspace_name}, or restart it if it runs."
    # The AI can also replace the socket with a link to another daemon, such
    # as the daemon of the host, so the open does not follow a link.
    try:
        socket_fd = os.open(dind_socket, os.O_PATH | os.O_NOFOLLOW)
    except OSError as open_error:
        raise CommandError(f"cannot open {dind_socket}: {open_error}. {hint}") from None
    try:
        # A link is opened as the link itself, and the type of the opened
        # file tells it apart.
        if not stat.S_ISSOCK(os.fstat(socket_fd).st_mode):
            raise CommandError(f"{dind_socket} is not a socket. {hint}")
        # Docker reaches the socket through the descriptor and not through
        # the path, so a swap after the open does not change the daemon.
        dind = ["docker", "-H", f"unix:///proc/self/fd/{socket_fd}"]
        ids = capture_checked(
            [*dind, "ps", "-q"],
            timeout_in_seconds=timeout_in_seconds,
            pass_fds=(socket_fd,),
        ).split()
        if ids:
            # The ids come from a daemon that the AI controls, so each id
            # must come after `--`, where Docker does not read options.
            run_checked(
                [*dind, "stop", "--", *ids],
                timeout_in_seconds=timeout_in_seconds,
                pass_fds=(socket_fd,),
            )
    finally:
        os.close(socket_fd)


class DindCleanup(Cleanup):
    """Stops the containers that remain on the dind of the workspace."""

    def __init__(self, configuration: DindGlobalConfiguration | None) -> None:
        self._configuration = configuration

    def run(self, spec: CleanupSpec) -> None:
        """Stops every container on the dind of the workspace of `spec`.

        Raises CommandError when stop_dind_containers fails.
        """
        stop_dind_containers(
            configuration=self._configuration,
            workspace_name=spec.workspace_name,
            timeout_in_seconds=spec.timeout_in_seconds,
        )


@dataclass(frozen=True, kw_only=True)
class DindGlobalScopedFeature(GlobalScopedFeature):
    """The feature dind with its configuration in the global scope."""

    configuration: DindGlobalConfiguration | None
    docker_host_handle: EnvHandle

    def container_recipe(self) -> ContainerRecipe:
        return DindContainerRecipe(
            configuration=self.configuration, docker_host_handle=self.docker_host_handle
        )

    def cleanup(self) -> Cleanup:
        return DindCleanup(self.configuration)


class DindUnscopedFeature(UnscopedFeature):
    """The Docker daemon that the host runs for the workspace."""

    name = _NAME
    # The guest may request the feature, because the host decides whether
    # the dind of the workspace runs.
    allowed_initiators = frozenset({Realm.HOST, Realm.GUEST})

    def __init__(self, reservation: EnvReservation) -> None:
        self._docker_host_handle = reservation.reserve(_DOCKER_HOST_VAR)

    def scope_globally(self, *, config: object | None, context: str) -> DindGlobalScopedFeature:
        configuration = (
            None if config is None else _parse_global_configuration(config, context=context)
        )
        return DindGlobalScopedFeature(
            unscoped_feature=self,
            configuration=configuration,
            docker_host_handle=self._docker_host_handle,
        )
