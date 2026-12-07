import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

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
    ContainerContribution,
    ContainerRecipe,
    EnvHandle,
    EnvReservation,
    FlavorScopedFeature,
    GlobalScopedFeature,
    ImageLayer,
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
    agent: str | MissingKey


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
            agent=reader.required_on_use(key=_AGENT_KEY, parse=_parse_agent_name)
        )


def _find_agent_socket(
    *,
    flavor_configuration: SshFlavorConfiguration,
    global_configuration: SshGlobalConfiguration,
    context: str,
) -> Path | MissingKey:
    """Returns the socket of the agent that `flavor_configuration` chooses.

    `flavor_configuration` is the configuration of ssh in a flavor, at the
    place `context`. Returns its MissingKey when it chooses no agent. Raises
    CommandError when `global_configuration` has no agents, or does not
    define the agent.
    """
    agent = flavor_configuration.agent
    if isinstance(agent, MissingKey):
        return agent
    agents = require(global_configuration.agents)
    if agent not in agents:
        agent_context = entry_context(context=context, key=_AGENT_KEY)
        raise CommandError(
            f"{agent_context} has the name {agent!r}, which the agents in the global scope do not"
            " define"
        )
    return agents[agent]


class SshImageLayer(ImageLayer):
    """The layer that creates ~/.ssh of the Unix user of the container for the volume."""

    def write_context(self, *, directory: Path) -> None:
        """Writes the Dockerfile of the layer into `directory`."""
        shutil.copyfile(_LAYER_SOURCE_DIR / "Dockerfile", directory / "Dockerfile")


class SshContainerRecipe(ContainerRecipe):
    """The recipe that gives the container the ssh-agent that the flavor chooses."""

    def __init__(self, *, agent_socket: Path | MissingKey, auth_sock_handle: EnvHandle) -> None:
        self._agent_socket = agent_socket
        self._auth_sock_handle = auth_sock_handle

    def contribute(self, spec: RecipeSpec) -> ContainerContribution:
        """Returns the mount of the agent, SSH_AUTH_SOCK and the volume of ~/.ssh.

        Raises CommandError when the flavor chooses no agent, or when the path
        of the agent is not a socket.
        """
        agent_socket = require(self._agent_socket)
        if not agent_socket.is_socket():
            raise CommandError(f"the agent {agent_socket} of {_NAME} is not a socket")
        return ContainerContribution(
            env={self._auth_sock_handle: _AGENT_TARGET},
            # The volume lets the programs in the box write known_hosts and
            # config. Each workspace has its own volume, so what they write
            # does not reach another workspace.
            volumes={_VOLUME_NAME: f"{spec.container_home}/.ssh"},
            bind_mounts=(BindMount(source=agent_socket, target=_AGENT_TARGET),),
        )


@dataclass(frozen=True, kw_only=True)
class SshFlavorScopedFeature(FlavorScopedFeature):
    """The feature ssh with its configuration in a flavor."""

    global_scoped_feature: "SshGlobalScopedFeature"
    # The socket of the agent that the flavor chooses.
    agent_socket: Path | MissingKey

    def image_layer(self) -> ImageLayer:
        return SshImageLayer()

    def container_recipe(self) -> ContainerRecipe:
        return SshContainerRecipe(
            agent_socket=self.agent_socket,
            auth_sock_handle=self.global_scoped_feature.auth_sock_handle,
        )


@dataclass(frozen=True, kw_only=True)
class SshGlobalScopedFeature(GlobalScopedFeature):
    """The feature ssh with its configuration in the global scope."""

    configuration: SshGlobalConfiguration
    auth_sock_handle: EnvHandle

    def scope_to_flavor(self, *, config: object, context: str) -> SshFlavorScopedFeature:
        """Returns the feature with the socket of the agent that `config` chooses.

        Raises CommandError when `config` chooses an agent, and the
        configuration in the global scope has no agents or does not define
        the agent.
        """
        return SshFlavorScopedFeature(
            global_scoped_feature=self,
            agent_socket=_find_agent_socket(
                flavor_configuration=_parse_flavor_configuration(config, context=context),
                global_configuration=self.configuration,
                context=context,
            ),
        )


class SshUnscopedFeature(UnscopedFeature):
    """The ssh-agent of the host, which holds only the keys that the programs in the box may use."""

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
