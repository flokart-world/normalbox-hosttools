import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import cast

from .. import HOSTTOOLS_ROOT
from ..entry_names import check_entry_name
from ..errors import CommandError
from ..parsing import (
    MappingReader,
    MissingKey,
    check_mapping,
    entry_context,
    parse_path,
    require,
)
from ..realm import Realm
from .base import (
    BindMount,
    ConfigurationParser,
    ContainerContribution,
    ContainerRecipe,
    EnvHandle,
    EnvReservation,
    GlobalScopedFeature,
    ImageLayer,
    LayerSpec,
    RecipeSpec,
    UnscopedFeature,
)

_NAME = "ssh"
_LAYER_SOURCE_DIR = HOSTTOOLS_ROOT / "image" / "features" / "ssh"
_AGENT_TARGET = "/run/normalbox/ssh-agent.sock"
_AUTH_SOCK_VAR = "SSH_AUTH_SOCK"
_VOLUME_NAME = "ssh"
_AGENT_KEY = "agent"


@dataclass(frozen=True)
class SshGlobalConfiguration:
    # The sockets of the ssh-agents on the host, by the name of the agent.
    agents: Mapping[str, Path] | MissingKey

    def __post_init__(self) -> None:
        if not isinstance(self.agents, MissingKey):
            object.__setattr__(self, "agents", MappingProxyType(dict(self.agents)))


@dataclass(frozen=True)
class SshFlavorConfiguration:
    # The name of the agent in the global scope whose socket the container
    # gets.
    agent: str


def _parse_agents(value: object, *, context: str) -> dict[str, Path]:
    return {
        check_entry_name(name, context=context): parse_path(
            path, context=entry_context(context=context, key=name)
        )
        for name, path in check_mapping(value, context=context).items()
    }


def _parse_global_configuration(value: object, *, context: str) -> SshGlobalConfiguration:
    with MappingReader(context=context, value=value) as reader:
        return SshGlobalConfiguration(
            agents=reader.required_on_use(key="agents", parse=_parse_agents)
        )


def _parse_agent_name(value: object, *, context: str) -> str:
    if not isinstance(value, str):
        raise CommandError(f"{context} must be a string")
    return value


def _parse_flavor_configuration(value: object, *, context: str) -> SshFlavorConfiguration:
    with MappingReader(context=context, value=value) as reader:
        return SshFlavorConfiguration(
            agent=reader.required(key=_AGENT_KEY, parse=_parse_agent_name)
        )


def _check_across_scopes(
    *,
    context: str,
    flavor_configuration: SshFlavorConfiguration,
    global_configuration: SshGlobalConfiguration,
) -> None:
    agent = flavor_configuration.agent
    if agent not in require(global_configuration.agents):
        agent_context = entry_context(context=context, key=_AGENT_KEY)
        raise CommandError(
            f"{agent_context} has the name {agent!r}, which the agents in the global scope do not"
            " define"
        )


class SshImageLayer(ImageLayer):
    """The layer that creates the directory ~/.ssh of the user for the volume of the feature."""

    def write_context(self, *, directory: Path, spec: LayerSpec) -> None:
        """Writes the Dockerfile of the layer into `directory`."""
        shutil.copyfile(_LAYER_SOURCE_DIR / "Dockerfile", directory / "Dockerfile")


def _find_agent_socket(*, spec: RecipeSpec, global_configuration: SshGlobalConfiguration) -> Path:
    """Returns the socket of the agent that the flavor of the run of `spec` names.

    `global_configuration` is the configuration of ssh in the global scope. Raises
    CommandError when the flavor has no configuration of ssh.
    """
    flavor_configuration = cast(
        SshFlavorConfiguration | None, spec.flavor_configurations.get(_NAME)
    )
    if flavor_configuration is None:
        raise CommandError(
            f"workspace {spec.workspace_name} has the feature {_NAME}, but its flavor names no"
            f" agent of {_NAME}"
        )
    # TODO: Find the socket when the configuration in a flavor is bound to
    # the feature, so that the recipe holds the socket.
    # The check across the scopes accepts the configuration in a flavor only
    # when the global scope defines its agent, so the lookup finds it.
    return require(global_configuration.agents)[flavor_configuration.agent]


class SshContainerRecipe(ContainerRecipe):
    """The recipe that gives the container the ssh-agent that the flavor names."""

    def __init__(
        self, *, global_configuration: SshGlobalConfiguration, auth_sock_handle: EnvHandle
    ) -> None:
        self._global_configuration = global_configuration
        self._auth_sock_handle = auth_sock_handle

    def contribute(self, spec: RecipeSpec) -> ContainerContribution:
        """Returns the mount of the agent, SSH_AUTH_SOCK and the volume of ~/.ssh.

        The global scope must define the agent that the flavor names. Raises
        CommandError when the flavor names no agent, or when the path of the
        agent is not a socket.
        """
        agent_socket = _find_agent_socket(
            spec=spec, global_configuration=self._global_configuration
        )
        if not agent_socket.is_socket():
            raise CommandError(f"the agent {agent_socket} of {_NAME} is not a socket")
        return ContainerContribution(
            env={self._auth_sock_handle: _AGENT_TARGET},
            # The volume lets the AI write known_hosts and config. Each
            # workspace has its own volume, so what the AI writes does not
            # reach another workspace.
            volumes={_VOLUME_NAME: f"{spec.container_home}/.ssh"},
            bind_mounts=(BindMount(source=agent_socket, target=_AGENT_TARGET),),
        )


@dataclass(frozen=True, kw_only=True)
class SshGlobalScopedFeature(GlobalScopedFeature):
    """The feature ssh with its configuration in the global scope."""

    configuration: SshGlobalConfiguration
    auth_sock_handle: EnvHandle

    def flavor_configuration_parser(self) -> ConfigurationParser:
        return _parse_flavor_configuration

    def check_across_scopes(self, *, context: str, flavor_configuration: object) -> None:
        """Raises CommandError when the agent of the flavor is not defined in the global scope.

        Also raises CommandError when the configuration in the global scope
        has no agents.
        """
        _check_across_scopes(
            context=context,
            flavor_configuration=cast(SshFlavorConfiguration, flavor_configuration),
            global_configuration=self.configuration,
        )

    def image_layer(self) -> ImageLayer:
        return SshImageLayer()

    def container_recipe(self) -> ContainerRecipe:
        return SshContainerRecipe(
            global_configuration=self.configuration, auth_sock_handle=self.auth_sock_handle
        )


class SshUnscopedFeature(UnscopedFeature):
    """The ssh-agent of the host, which holds only the keys that an AI may use."""

    name = _NAME
    # The agent gives the keys of the host to the guest, so only the host
    # may decide to give them.
    allowed_initiators = frozenset({Realm.HOST})

    def __init__(self, reservation: EnvReservation) -> None:
        self._auth_sock_handle = reservation.reserve(_AUTH_SOCK_VAR)

    def scope_globally(self, *, config: object, context: str) -> SshGlobalScopedFeature:
        return SshGlobalScopedFeature(
            unscoped_feature=self,
            configuration=_parse_global_configuration(config, context=context),
            auth_sock_handle=self._auth_sock_handle,
        )
