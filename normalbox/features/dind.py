import os
import stat
from dataclasses import dataclass
from pathlib import Path

from ..commands import capture_checked, run_checked
from ..configuration_scope import ConfigurationScope, check_no_configuration
from ..errors import CommandError
from ..parsing import MappingReader, MissingKey, parse_path, require
from ..realm import Realm
from .base import (
    BindMount,
    Cleanup,
    CleanupSpec,
    ContainerContribution,
    ContainerRecipe,
    EnvHandle,
    EnvReservation,
    FlavorScopedFeature,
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
    # The directory on the host that holds 1 directory of DinD for each
    # workspace, with the name of the workspace.
    root: Path | MissingKey


def _parse_global_configuration(value: object, *, context: str) -> DindGlobalConfiguration:
    with MappingReader(context=context, value=value) as reader:
        return DindGlobalConfiguration(root=reader.required_on_use(key="root", parse=parse_path))


def _find_dind_dir(*, configuration: DindGlobalConfiguration, workspace_name: str) -> Path:
    """Returns the directory of the DinD of the workspace `workspace_name`.

    `configuration` is the configuration of dind in the global scope.
    Raises CommandError when `configuration` has no root.
    """
    return require(configuration.root) / workspace_name


class DindContainerRecipe(ContainerRecipe):
    """The mount of the directory of the DinD of the workspace, with DOCKER_HOST."""

    def __init__(
        self, *, configuration: DindGlobalConfiguration, docker_host_handle: EnvHandle
    ) -> None:
        self._configuration = configuration
        self._docker_host_handle = docker_host_handle

    def contribute(self, spec: RecipeSpec) -> ContainerContribution:
        """Returns the mount of the directory of the DinD at /run/dind, and DOCKER_HOST.

        Raises CommandError when the configuration of dind in the global
        scope has no root, or when the directory of the DinD of the
        workspace does not exist.
        """
        dind_dir = _find_dind_dir(
            configuration=self._configuration, workspace_name=spec.workspace_name
        )
        if not dind_dir.is_dir():
            raise CommandError(
                f"{dind_dir} does not exist. Start the DinD of workspace"
                f" {spec.workspace_name} on the host first."
            )
        return ContainerContribution(
            env={self._docker_host_handle: f"unix://{_TARGET}/{_SOCKET_NAME}"},
            bind_mounts=(BindMount(source=dind_dir, target=_TARGET),),
        )


def stop_dind_containers(
    *,
    configuration: DindGlobalConfiguration,
    workspace_name: str,
    timeout_in_seconds: float,
) -> None:
    """Stops every container on the DinD of the workspace `workspace_name`.

    `configuration` is the configuration of dind in the global scope, which
    gives the directory of the DinD. Raises CommandError in the following
    cases:
    - `configuration` has no root.
    - The socket of the DinD cannot be opened, or is not a socket.
    - Docker fails, or does not finish in `timeout_in_seconds` seconds.
    """
    dind_socket = (
        _find_dind_dir(configuration=configuration, workspace_name=workspace_name) / _SOCKET_NAME
    )
    # An attacker in the box can remove the socket, because the box mounts the
    # directory of the socket with write access. A missing socket therefore
    # does not show that the DinD has stopped, so the hint also names a
    # restart, which creates the socket again.
    hint = f"Start the DinD of workspace {workspace_name}, or restart it if it runs."
    # An attacker can also replace the socket with a link to another daemon,
    # such as the daemon of the host, so the open does not follow a link.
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
            # The ids come from a daemon that an attacker can control, so each
            # id must come after `--`, where Docker does not read options.
            run_checked(
                [*dind, "stop", "--", *ids],
                timeout_in_seconds=timeout_in_seconds,
                pass_fds=(socket_fd,),
            )
    finally:
        os.close(socket_fd)


class DindCleanup(Cleanup):
    """Stops the containers that remain on the DinD of the workspace."""

    def __init__(self, configuration: DindGlobalConfiguration) -> None:
        self._configuration = configuration

    def run(self, spec: CleanupSpec) -> None:
        """Stops every container on the DinD of the workspace of `spec`.

        Raises CommandError when stop_dind_containers fails.
        """
        stop_dind_containers(
            configuration=self._configuration,
            workspace_name=spec.workspace_name,
            timeout_in_seconds=spec.timeout_in_seconds,
        )


@dataclass(frozen=True, kw_only=True)
class DindFlavorScopedFeature(FlavorScopedFeature):
    """The feature dind in a flavor, where it takes no configuration."""

    global_scoped_feature: "DindGlobalScopedFeature"

    def container_recipe(self) -> ContainerRecipe:
        return DindContainerRecipe(
            configuration=self.global_scoped_feature.configuration,
            docker_host_handle=self.global_scoped_feature.docker_host_handle,
        )


@dataclass(frozen=True, kw_only=True)
class DindGlobalScopedFeature(GlobalScopedFeature):
    """The feature dind with its configuration in the global scope."""

    configuration: DindGlobalConfiguration
    docker_host_handle: EnvHandle

    def cleanup(self) -> Cleanup:
        return DindCleanup(self.configuration)

    def scope_to_flavor(self, *, config: object, context: str) -> DindFlavorScopedFeature:
        """Returns the feature in a flavor.

        Raises CommandError when `config` is not an empty mapping, because
        the feature takes no configuration in a flavor.
        """
        check_no_configuration(
            config, context=context, feature_name=_NAME, scope=ConfigurationScope.FLAVOR
        )
        return DindFlavorScopedFeature(global_scoped_feature=self)


class DindUnscopedFeature(UnscopedFeature):
    """The Docker daemon that the host runs for the workspace."""

    name = _NAME
    # The guest may request the feature, because the host decides whether
    # the DinD of the workspace runs.
    allowed_initiators = frozenset({Realm.HOST, Realm.GUEST})

    def __init__(self, reservation: EnvReservation) -> None:
        self._docker_host_handle = reservation.reserve(_DOCKER_HOST_VAR)

    def scope_globally(self, *, config: object, context: str) -> DindGlobalScopedFeature:
        return DindGlobalScopedFeature(
            unscoped_feature=self,
            configuration=_parse_global_configuration(config, context=context),
            docker_host_handle=self._docker_host_handle,
        )
