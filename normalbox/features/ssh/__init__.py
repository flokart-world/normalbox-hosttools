import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from ...entry_names import check_entry_name
from ...errors import CommandError
from ...parsing import (
    MappingReader,
    MissingKey,
    check_mapping,
    entry_context,
    parse_path,
    require,
)
from ...realm import Realm
from ...terminal_text import quote_untrusted_path
from ..base import (
    BindMount,
    ContainerContribution,
    ContainerRecipe,
    EnvHandle,
    EnvReservation,
    FlavorScopedFeature,
    GlobalScopedFeature,
    ImageLayer,
    NameEffect,
    RecipeSpec,
    UnscopedFeature,
    WorkspaceVolumeMount,
)
from .agent_filter import AgentFilter

_NAME = "ssh"
_LAYER_SOURCE_DIR = Path(__file__).parent / "image"
_AGENT_TARGET = "/run/normalbox/ssh-agent.sock"
_FILTER_SOCKET_NAME = "agent.sock"
_AUTH_SOCK_VAR = "SSH_AUTH_SOCK"
_VOLUME_NAME = "dotssh"
_AGENT_KEY = "agent"


@dataclass(frozen=True)
class SshGlobalConfiguration:
    agents: Mapping[str, Path] | MissingKey

    def __post_init__(self) -> None:
        if not isinstance(self.agents, MissingKey):
            object.__setattr__(self, "agents", MappingProxyType(dict(self.agents)))


@dataclass(frozen=True)
class SshFlavorConfiguration:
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
    def write_context(self, *, directory: Path) -> None:
        shutil.copyfile(_LAYER_SOURCE_DIR / "Dockerfile", directory / "Dockerfile")


class SshContainerRecipe(ContainerRecipe):
    def __init__(self, *, agent_socket: Path | MissingKey, auth_sock_handle: EnvHandle) -> None:
        self._agent_socket = agent_socket
        self._auth_sock_handle = auth_sock_handle

    def contribute(self, spec: RecipeSpec) -> ContainerContribution:
        agent_socket = require(self._agent_socket)
        if not agent_socket.is_socket():
            raise CommandError(
                f"the agent {quote_untrusted_path(agent_socket)} of {_NAME} is not a socket"
            )
        filter_socket = spec.runtime_dir / _FILTER_SOCKET_NAME
        return ContainerContribution(
            env={self._auth_sock_handle: _AGENT_TARGET},
            mounts=(
                # The volume lets the programs in the box write known_hosts
                # and config. Each workspace has its own volume, so what they
                # write does not reach another workspace.
                WorkspaceVolumeMount(name=_VOLUME_NAME, target=f"{spec.container_home}/.ssh"),
                BindMount(source=filter_socket, target=_AGENT_TARGET),
            ),
            workers=(AgentFilter(exposed=filter_socket, original=agent_socket, warn=spec.warn),),
        )


@dataclass(frozen=True, kw_only=True)
class SshFlavorScopedFeature(FlavorScopedFeature):
    global_scoped_feature: "SshGlobalScopedFeature"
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
    configuration: SshGlobalConfiguration
    auth_sock_handle: EnvHandle

    def paths_that_no_workspace_may_overlap(self) -> tuple[Path, ...]:
        agents = self.configuration.agents
        return () if isinstance(agents, MissingKey) else tuple(agents.values())

    def scope_to_flavor(self, *, config: object, context: str) -> SshFlavorScopedFeature:
        return SshFlavorScopedFeature(
            global_scoped_feature=self,
            agent_socket=_find_agent_socket(
                flavor_configuration=_parse_flavor_configuration(config, context=context),
                global_configuration=self.configuration,
                context=context,
            ),
        )


class SshUnscopedFeature(UnscopedFeature):
    name = _NAME
    # The agent gives the keys of the host to the guest, so only the host
    # may decide to give them.
    name_effects_by_realm = MappingProxyType({Realm.HOST: NameEffect.ENABLES})

    def __init__(self, reservation: EnvReservation) -> None:
        self._auth_sock_handle = reservation.reserve(_AUTH_SOCK_VAR)

    def scope_globally(self, *, config: object, context: str) -> SshGlobalScopedFeature:
        return SshGlobalScopedFeature(
            unscoped_feature=self,
            configuration=_parse_global_configuration(config, context=context),
            auth_sock_handle=self._auth_sock_handle,
        )
