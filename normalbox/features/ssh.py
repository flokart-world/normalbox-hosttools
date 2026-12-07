import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import cast

from .. import HOSTTOOLS_ROOT
from ..entry_names import check_entry_name
from ..errors import CommandError
from ..parsing import MappingReader, check_mapping, entry_context, parse_path
from ..realm import Realm
from .base import (
    BindMount,
    ConfigurationParser,
    ContainerContribution,
    ContainerRecipe,
    EnvHandle,
    EnvReservation,
    Feature,
    ImageLayer,
    LayerSpec,
    RecipeSpec,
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
    agents: Mapping[str, Path]

    def __post_init__(self) -> None:
        object.__setattr__(self, "agents", MappingProxyType(dict(self.agents)))


@dataclass(frozen=True)
class SshFlavorConfiguration:
    # The name of the agent in the global scope whose socket the container
    # gets.
    agent: str


def _parse_agents(context: str, value: object) -> dict[str, Path]:
    return {
        check_entry_name(context, name): parse_path(entry_context(context, key=name), path)
        for name, path in check_mapping(context, value).items()
    }


def _parse_global_configuration(context: str, value: object) -> SshGlobalConfiguration:
    with MappingReader(context, value) as reader:
        return SshGlobalConfiguration(agents=reader.required("agents", parse=_parse_agents))


def _parse_agent_name(context: str, value: object) -> str:
    if not isinstance(value, str):
        raise CommandError(f"{context} must be a string")
    return value


def _parse_flavor_configuration(context: str, value: object) -> SshFlavorConfiguration:
    with MappingReader(context, value) as reader:
        return SshFlavorConfiguration(agent=reader.required(_AGENT_KEY, parse=_parse_agent_name))


def _check_across_scopes(
    context: str,
    *,
    flavor_configuration: SshFlavorConfiguration,
    global_configuration: SshGlobalConfiguration | None,
) -> None:
    agent = flavor_configuration.agent
    if global_configuration is None or agent not in global_configuration.agents:
        raise CommandError(
            f"{entry_context(context, key=_AGENT_KEY)} has the name {agent!r}, which the agents"
            " in the global scope do not define"
        )


class SshImageLayer(ImageLayer):
    """The layer that creates the directory ~/.ssh of the user for the volume of the feature."""

    def write_context(self, directory: Path, spec: LayerSpec) -> None:
        """Writes the Dockerfile of the layer into `directory`."""
        shutil.copyfile(_LAYER_SOURCE_DIR / "Dockerfile", directory / "Dockerfile")


def _find_agent_socket(spec: RecipeSpec) -> Path:
    """Returns the socket of the agent that the flavor of the run of `spec` names.

    Raises CommandError when the flavor has no configuration of ssh.
    """
    flavor_configuration = cast(
        SshFlavorConfiguration | None, spec.flavor_configurations.get(_NAME)
    )
    if flavor_configuration is None:
        raise CommandError(
            f"workspace {spec.workspace_name} has the feature {_NAME}, but its flavor names no"
            f" agent of {_NAME}"
        )
    global_configuration = cast(SshGlobalConfiguration, spec.global_configurations[_NAME])
    return global_configuration.agents[flavor_configuration.agent]


class SshContainerRecipe(ContainerRecipe):
    """The recipe that gives the container the ssh-agent that the flavor names."""

    def __init__(self, auth_sock_handle: EnvHandle) -> None:
        self._auth_sock_handle = auth_sock_handle

    def contribute(self, spec: RecipeSpec) -> ContainerContribution:
        """Returns the mount of the agent, SSH_AUTH_SOCK and the volume of ~/.ssh.

        The global scope must define the agent that the flavor names. Raises
        CommandError when the flavor names no agent, or when the path of the
        agent is not a socket.
        """
        agent_socket = _find_agent_socket(spec)
        if not agent_socket.is_socket():
            raise CommandError(f"the agent {agent_socket} of {_NAME} is not a socket")
        return ContainerContribution(
            env={self._auth_sock_handle: _AGENT_TARGET},
            # The volume lets the AI write known_hosts and config. Each
            # workspace has its own volume, so what the AI writes does not
            # reach another workspace.
            volumes={_VOLUME_NAME: f"{spec.container_home}/.ssh"},
            bind_mounts=(BindMount(agent_socket, _AGENT_TARGET),),
        )


class SshFeature(Feature):
    """The ssh-agent of the host, which holds only the keys that an AI may use."""

    name = _NAME
    # The agent gives the keys of the host to the guest, so only the host
    # may decide to give them.
    allowed_initiators = frozenset({Realm.HOST})

    def __init__(self, reservation: EnvReservation) -> None:
        self._auth_sock_handle = reservation.reserve(_AUTH_SOCK_VAR)

    def flavor_configuration_parser(self) -> ConfigurationParser:
        return _parse_flavor_configuration

    def global_configuration_parser(self) -> ConfigurationParser:
        return _parse_global_configuration

    def check_across_scopes(
        self, context: str, *, flavor_configuration: object, global_configuration: object | None
    ) -> None:
        """Raises CommandError when the agent of the flavor is not defined in the global scope."""
        _check_across_scopes(
            context,
            flavor_configuration=cast(SshFlavorConfiguration, flavor_configuration),
            global_configuration=cast(SshGlobalConfiguration | None, global_configuration),
        )

    def image_layer(self) -> ImageLayer:
        return SshImageLayer()

    def container_recipe(self) -> ContainerRecipe:
        return SshContainerRecipe(self._auth_sock_handle)
