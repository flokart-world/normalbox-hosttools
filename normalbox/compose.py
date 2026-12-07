"""Builds the Compose project of a workspace.

The mounts, capabilities, devices and published ports of the containers
come only from this module and from the features of the host. A workspace
cannot add any of them, because a container on the rootful daemon could then
reach the host.
"""

import copy
import json
import os
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass, replace
from pathlib import Path

from . import callback_relay, proxy, seccomp, tokens
from .errors import CommandError
from .features.base import App, DependencySet, EnvEntry, EnvHandle, RecipeSpec
from .files import PRIVATE_FILE_MODE, make_private_directory, write_atomically
from .guest_config import GUEST_CONFIG_FILE_NAME, GeneratedSource, GuestConfig
from .images import image_name
from .trust import Trust, Upstream
from .workspace import Workspace

APP_PORT = 8000
COMPOSE_FILE_NAME = "compose.json"
PROXY_CONFIG_FILE_NAME = "proxy.conf"
SECCOMP_PROFILE_FILE_NAME = "seccomp.json"

_BOX_SERVICE = "box"
# A new /tmp at each start of the box removes the files of the previous run,
# such as the sockets of programs that stopped. Docker 29.10.1 mounted a tmpfs
# with noexec when the options did not include exec, but tests in the box write
# stub programs into a temporary directory and run them.
_BOX_TMPFS = "/tmp:size=2g,mode=1777,exec"
_PROXY_SERVICE = "proxy"
_TOKEN_TARGET = "/run/normalbox/token"
_TIMEZONE_FILE = "/etc/timezone"

_WORKSPACE_VAR = "NORMALBOX_WORKSPACE"
_APP_PORT_VAR = "NORMALBOX_APP_PORT"

# A name is reserved even in a run that does not set it, so that the
# validity of a config.yaml does not depend on the grants of the host.
RESERVED_ENV_NAMES = frozenset(
    {
        _WORKSPACE_VAR,
        _APP_PORT_VAR,
    }
)


@dataclass(frozen=True, kw_only=True)
class ProjectPlan:
    """What a run of a workspace writes, creates and reports before it starts the containers.

    `document` holds the values as the containers must get them, without the
    escape of Compose. `proxy_config` is None when no proxy runs.
    `host_directories` must exist on the host before the project starts.
    """

    document: dict
    seccomp_profile: dict
    proxy_config: str | None
    host_directories: tuple[Path, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class PlanDraft:
    """A plan that does not yet name the image of the proxy.

    Selecting the image needs the network, so it is a step of its own after
    the draft, and a mistake in the configuration is reported without the
    network.
    """

    # The plan is private, because its document cannot start the containers.
    _plan: ProjectPlan

    def finish(self, *, select_nginx_image: Callable[[], str]) -> ProjectPlan:
        """Returns the plan with the selected image of the proxy.

        Calls `select_nginx_image`, which returns the image of nginx with its
        digest, only when the run starts a proxy.

        Raises CommandError when the image cannot be selected.
        """
        document = copy.deepcopy(self._plan.document)
        services = document["services"]
        if _PROXY_SERVICE in services:
            services[_PROXY_SERVICE]["image"] = select_nginx_image()
        return replace(self._plan, document=document)


def compose_file_path(ws: Workspace) -> Path:
    """Returns the path of the Compose file of the current run."""
    return ws.runtime_dir / COMPOSE_FILE_NAME


def proxy_config_path(ws: Workspace) -> Path:
    """Returns the path of the configuration of the proxy of the current run."""
    return ws.runtime_dir / PROXY_CONFIG_FILE_NAME


def seccomp_profile_path(ws: Workspace) -> Path:
    """Returns the path of the seccomp profile of the box of the current run."""
    return ws.runtime_dir / SECCOMP_PROFILE_FILE_NAME


def _build_bind_mount(*, source: Path, target: str, read_only: bool = False) -> dict:
    mount = {"type": "bind", "source": os.fspath(source), "target": target}
    if read_only:
        mount["read_only"] = True
    return mount


def _build_volume_mount(*, name: str, target: str) -> dict:
    return {"type": "volume", "source": name, "target": target}


def _resolve_env(
    env: Mapping[EnvHandle, str], *, feature_name: str, env_ledger: Mapping[EnvHandle, EnvEntry]
) -> dict[str, str]:
    """Returns `env` of the feature `feature_name` by the names that `env_ledger` gives.

    Raises CommandError when a handle in `env` is not in `env_ledger`, or is a
    handle of another feature, because the feature did not reserve the
    variable then.
    """
    resolved = {}
    for handle, value in env.items():
        entry = env_ledger.get(handle)
        if entry is None or entry.feature_name != feature_name:
            raise CommandError(
                f"feature {feature_name} sets an environment variable that it did not reserve"
            )
        resolved[entry.env_name] = value
    return resolved


def _check_names_not_already_set(
    contributed_names: Set[str], *, feature_name: str, existing_names: Set[str]
) -> None:
    """Raises CommandError when the feature `feature_name` sets a name in `existing_names`."""
    clashing = sorted(contributed_names & existing_names)
    if clashing:
        raise CommandError(
            f"feature {feature_name} sets names that are already set: " + ", ".join(clashing)
        )


def _check_env_names(feature_env_names: Set[str], *, config: GuestConfig) -> None:
    """Raises CommandError when env of `config` sets a name that the host tools set.

    The host tools set the names in RESERVED_ENV_NAMES, and the features
    reserve `feature_env_names`.
    """
    reserved = sorted((RESERVED_ENV_NAMES | feature_env_names) & config.env.keys())
    if reserved:
        raise CommandError(
            f"env of {GUEST_CONFIG_FILE_NAME} must not set the names that the host tools set: "
            + ", ".join(reserved)
        )


def _build_workspace_env(*, config: GuestConfig, proxy_token: str | None) -> dict[str, str]:
    env = {}
    for name, value in config.env.items():
        if value is GeneratedSource.PROXY_TOKEN:
            # parse_guest_config rejects a proxy token without upstreams.
            assert proxy_token is not None
            env[name] = proxy_token
        else:
            env[name] = value
    return env


def _build_proxy_service(*, ws: Workspace, upstreams: tuple[Upstream, ...]) -> dict:
    # An upstream becomes a host name in the network of the project.
    names = [upstream.name for upstream in upstreams]
    clashing = sorted({_BOX_SERVICE, _PROXY_SERVICE} & set(names))
    if clashing:
        raise CommandError(
            f"upstreams must not have the name of a service of normalbox: {', '.join(clashing)}"
        )
    secret_mounts = [
        _build_bind_mount(
            source=upstream.secret_path, target=proxy.secret_target(upstream), read_only=True
        )
        for upstream in upstreams
    ]
    return {
        "command": proxy.COMMAND,
        # The secret files can be read only by the host user (trust.py).
        "user": f"{os.getuid()}:{os.getgid()}",
        "tmpfs": [
            f"{path}:uid={os.getuid()},gid={os.getgid()},mode=0700" for path in proxy.WRITABLE_DIRS
        ],
        "volumes": [
            _build_bind_mount(
                source=proxy_config_path(ws), target=proxy.CONFIG_TARGET, read_only=True
            ),
            _build_bind_mount(
                source=proxy.SCRIPT_SOURCE, target=proxy.SCRIPT_TARGET, read_only=True
            ),
            *secret_mounts,
        ],
        "networks": {"default": {"aliases": names}},
    }


def build_plan_draft(
    *,
    ws: Workspace,
    config: GuestConfig,
    workspace_dependency_set: DependencySet,
    env_ledger: Mapping[EnvHandle, EnvEntry],
    app: App,
    trust: Trust,
    port: int,
) -> PlanDraft:
    """Returns the draft of the plan of the Compose project of a run of `ws`.

    `workspace_dependency_set` holds the features and the integrations of the
    run. The container gets the contributions of the container recipes of
    these features. The recipes get these integrations and the
    configurations in the flavor of `ws`. The box runs `app`.

    `env_ledger` gives the feature and the name of each handle of an
    environment variable that the registry of the features issued. The
    ledger holds also the handles of the features outside
    `workspace_dependency_set`, because the names of all of them are reserved
    against config.yaml in every run.

    `trust` gives `home`, the directory on the host that holds the shared
    files of the person, and the configurations in the global scope. The
    recipes also get them.
    The app is published on 127.0.0.1:`port`. The call issues a new proxy
    token and reads the secrets of the requested upstreams to check them,
    but uses no network and changes no file.

    Raises CommandError in the following cases:
    - env of `config` sets a name in RESERVED_ENV_NAMES, or a name that a
      feature of the registry reserved, even a feature that the run does not
      use.
    - `config` requests an upstream that the grant of `ws` does not have, or
      the proxy cannot be configured for an upstream.
    - The container recipe of a feature raises it.
    - The container recipe of a feature sets an environment variable that
      the feature did not reserve.
    - The container recipe of a feature sets a name of an environment
      variable or of a volume that the host tools or another feature set.
    """
    _check_env_names(
        {entry.env_name for entry in env_ledger.values()},
        config=config,
    )
    warnings: list[str] = []
    recipe_spec = RecipeSpec(
        workspace_name=ws.name,
        container_root=ws.container_root,
        container_home=f"/home/{config.user}",
        host_home=trust.home,
        flavor_configurations=ws.grant.flavor.configurations,
        global_configurations=trust.global_configurations,
        integrations=workspace_dependency_set.integrations,
    )
    host_env = {
        _WORKSPACE_VAR: ws.container_root,
        _APP_PORT_VAR: str(APP_PORT),
    }
    named_volumes: dict[str, str] = {}
    feature_mounts = []
    host_directories = []
    for feature in workspace_dependency_set.features:
        recipe = feature.container_recipe()
        if recipe is None:
            continue
        contribution = recipe.contribute(recipe_spec)
        feature_env = _resolve_env(
            contribution.env,
            feature_name=feature.name,
            env_ledger=env_ledger,
        )
        feature_volumes = {
            f"{ws.project}-{name}": target for name, target in contribution.volumes.items()
        }
        _check_names_not_already_set(
            feature_env.keys(),
            feature_name=feature.name,
            existing_names=RESERVED_ENV_NAMES,
        )
        _check_names_not_already_set(
            feature_volumes.keys(),
            feature_name=feature.name,
            existing_names=named_volumes.keys(),
        )
        host_env.update(feature_env)
        named_volumes.update(feature_volumes)
        feature_mounts.extend(
            _build_bind_mount(source=mount.source, target=mount.target, read_only=mount.read_only)
            for mount in contribution.bind_mounts
        )
        host_directories.extend(contribution.host_directories)
        warnings.extend(contribution.warnings)
    volumes = [
        _build_bind_mount(source=ws.root, target=ws.container_root),
        _build_bind_mount(source=ws.token_path, target=_TOKEN_TARGET, read_only=True),
        *(_build_volume_mount(name=name, target=target) for name, target in named_volumes.items()),
    ]
    if Path(_TIMEZONE_FILE).is_file():
        volumes.append(
            _build_bind_mount(source=Path(_TIMEZONE_FILE), target=_TIMEZONE_FILE, read_only=True)
        )
    volumes.extend(feature_mounts)

    box: dict = {
        "image": image_name(ws),
        "command": list(app.command()),
        "init": True,
        "user": config.user,
        "working_dir": ws.container_root,
        "security_opt": [f"seccomp={seccomp_profile_path(ws)}"],
        "ports": [f"127.0.0.1:{port}:{APP_PORT}"],
        "volumes": volumes,
        "tmpfs": [_BOX_TMPFS],
        # A program in the box that waits for a callback on port 0 gets a port
        # in the range of the callback ports. Claude Code 2.1.332 calls
        # `listen(0, "127.0.0.1")` for the callback of its sign-in. The range
        # also limits the source ports of the connections that the box opens.
        # When the box closes a connection first, the port stays in TIME_WAIT
        # for 60 seconds, so such connections to 1 destination are limited to
        # about 160 per second.
        "sysctls": {
            "net.ipv4.ip_local_port_range": (
                f"{callback_relay.CALLBACK_PORT_FIRST} {callback_relay.CALLBACK_PORT_LAST}"
            )
        },
    }
    services = {_BOX_SERVICE: box}

    upstreams = ws.grant.select_upstreams(config.upstreams)
    proxy_token = None
    proxy_config = None
    if upstreams:
        services[_PROXY_SERVICE] = _build_proxy_service(ws=ws, upstreams=upstreams)
        proxy_token = tokens.generate_token()
        proxy_config = proxy.build_config(upstreams=upstreams, proxy_token=proxy_token)
        box["depends_on"] = [_PROXY_SERVICE]

    box["environment"] = {
        **_build_workspace_env(config=config, proxy_token=proxy_token),
        **host_env,
    }
    document = {
        "name": ws.project,
        "services": services,
        "volumes": {name: {"name": name} for name in named_volumes},
    }
    return PlanDraft(
        ProjectPlan(
            document=document,
            seccomp_profile=seccomp.build_profile(),
            proxy_config=proxy_config,
            host_directories=tuple(host_directories),
            warnings=tuple(warnings),
        )
    )


def _escape_interpolation(text: str) -> str:
    # Compose replaces `${NAME}` in every value of the file with a variable
    # of the host. No value of normalbox needs that, and a value from the
    # workspace must reach the container as written. The escape applies to
    # the keys too, but a key never holds '$', because the names of
    # services, volumes and variables do not allow it.
    return text.replace("$", "$$")


def write_plan(plan: ProjectPlan, *, ws: Workspace) -> Path:
    """Writes the files of `plan` in the runtime directory of `ws`.

    Also creates the host directories of `plan`. Returns the path of the
    Compose file. The Compose file and the configuration of the proxy hold
    the proxy token, so only the owner can read the files.
    """
    # The source of a bind mount must exist. The user creates it, so that
    # the user and not the daemon owns it.
    for directory in plan.host_directories:
        directory.mkdir(parents=True, exist_ok=True)
    make_private_directory(ws.runtime_dir)
    write_atomically(
        json.dumps(plan.seccomp_profile), path=seccomp_profile_path(ws), mode=PRIVATE_FILE_MODE
    )
    if plan.proxy_config is None:
        proxy_config_path(ws).unlink(missing_ok=True)
    else:
        write_atomically(plan.proxy_config, path=proxy_config_path(ws), mode=PRIVATE_FILE_MODE)
    compose_file = compose_file_path(ws)
    write_atomically(
        _escape_interpolation(json.dumps(plan.document, indent=2)),
        path=compose_file,
        mode=PRIVATE_FILE_MODE,
    )
    return compose_file


def remove_plan_files(ws: Workspace) -> None:
    """Removes the files that `write_plan` wrote, if they exist."""
    for path in (compose_file_path(ws), proxy_config_path(ws), seccomp_profile_path(ws)):
        path.unlink(missing_ok=True)
