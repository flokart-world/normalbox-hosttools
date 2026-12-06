"""Builds the Compose project of a workspace.

The mounts, capabilities, devices and published ports of the containers
come only from this module and from the features of the host. A workspace
cannot add any of them, because a container on the rootful daemon could then
reach the host.
"""

import copy
import json
import os
from collections.abc import Mapping, Set
from dataclasses import dataclass, replace
from pathlib import Path

from . import callback_relay, proxy, seccomp, tokens
from .config import CONFIG_FILE_NAME, Config, GeneratedSource
from .errors import CommandError
from .features.base import DependencySet, EnvEntry, EnvMark, RunPaths
from .features.dind import DindFeature
from .features.vscode import collect_vscode_extensions
from .files import PRIVATE_FILE_MODE, make_private_directory, write_atomically
from .image import IMAGE_ENV_NAMES, image_name
from .releases import NginxImageSource
from .trust import TRUST_FILE_NAME, Trust, Upstream
from .workspace import Workspace


EDITOR_PORT = 8000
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
_SSH_AGENT_TARGET = "/run/normalbox/ssh-agent.sock"
_DIND_TARGET = "/run/dind"
_TIMEZONE_FILE = "/etc/timezone"

_WORKSPACE_VAR = "NORMALBOX_WORKSPACE"
_EDITOR_PORT_VAR = "NORMALBOX_EDITOR_PORT"
_EXTENSIONS_VAR = "NORMALBOX_EXTENSIONS"
_SSH_AUTH_SOCK_VAR = "SSH_AUTH_SOCK"
_DOCKER_HOST_VAR = "DOCKER_HOST"

# A name is reserved even in a run that does not set it, so that the
# validity of a config.yaml does not depend on the grants of the host.
RESERVED_ENV_NAMES = frozenset(
    {
        _WORKSPACE_VAR,
        _EDITOR_PORT_VAR,
        # The image sets them, and the environment of the service would
        # replace the values of the image.
        *IMAGE_ENV_NAMES,
        _EXTENSIONS_VAR,
        _SSH_AUTH_SOCK_VAR,
        _DOCKER_HOST_VAR,
    }
)


@dataclass(frozen=True)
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

    def finish(self, *, nginx_image_source: NginxImageSource) -> ProjectPlan:
        """Returns the plan with the selected image of the proxy.

        Uses `nginx_image_source`, which records the current image of nginx,
        only when the run starts a proxy.

        Raises CommandError when the image cannot be selected.
        """
        document = copy.deepcopy(self._plan.document)
        services = document["services"]
        if _PROXY_SERVICE in services:
            services[_PROXY_SERVICE]["image"] = nginx_image_source.record_and_select()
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


def _build_bind_mount(source: Path, target: str, *, read_only: bool = False) -> dict:
    mount = {"type": "bind", "source": os.fspath(source), "target": target}
    if read_only:
        mount["read_only"] = True
    return mount


def _build_volume_mount(*, name: str, target: str) -> dict:
    return {"type": "volume", "source": name, "target": target}


def _build_home_mounts(host_home: Path, container_home: str) -> list[dict]:
    # The files are mounted read-only, because an AI that writes them could
    # make the git of every other workspace run its code.
    mounts = []
    for source, target in (
        (host_home / ".gitconfig", f"{container_home}/.gitconfig"),
        # The key files stay on the host. Only the files that ssh reads to
        # check hosts are given.
        (host_home / ".ssh" / "known_hosts", f"{container_home}/.ssh/known_hosts"),
        (host_home / ".ssh" / "config", f"{container_home}/.ssh/config"),
    ):
        if source.is_file():
            mounts.append(_build_bind_mount(source, target, read_only=True))
    return mounts


def _resolve_env(
    feature_name: str, env: Mapping[EnvMark, str], env_ledger: Mapping[EnvMark, EnvEntry]
) -> dict[str, str]:
    """Returns `env` of the feature `feature_name` by the names that `env_ledger` gives.

    Raises CommandError when a mark in `env` is not in `env_ledger`, or is a
    mark of another feature, because the feature did not reserve the
    variable then.
    """
    resolved = {}
    for mark, value in env.items():
        entry = env_ledger.get(mark)
        if entry is None or entry.feature_name != feature_name:
            raise CommandError(
                f"feature {feature_name} sets an environment variable that it did not reserve"
            )
        resolved[entry.env_name] = value
    return resolved


def _check_not_already_set(
    feature_name: str, *, contributed_names: Set[str], existing_names: Set[str]
) -> None:
    """Raises CommandError when the feature `feature_name` sets a name in `existing_names`."""
    clashing = sorted(contributed_names & existing_names)
    if clashing:
        raise CommandError(
            f"feature {feature_name} sets names that are already set: " + ", ".join(clashing)
        )


def _check_env_names(config: Config, feature_env_names: Set[str]) -> None:
    """Raises CommandError when env of `config` sets a name that the host tools set.

    The host tools set the names in RESERVED_ENV_NAMES, and the features
    reserve `feature_env_names`.
    """
    reserved = sorted((RESERVED_ENV_NAMES | feature_env_names) & config.env.keys())
    if reserved:
        raise CommandError(
            f"env of {CONFIG_FILE_NAME} must not set the names that the host tools set: "
            + ", ".join(reserved)
        )


def _build_workspace_env(config: Config, proxy_token: str | None) -> dict[str, str]:
    env = {}
    for name, value in config.env.items():
        if value is GeneratedSource.PROXY_TOKEN:
            # parse_config rejects a proxy token without upstreams.
            assert proxy_token is not None
            env[name] = proxy_token
        else:
            env[name] = value
    return env


def _build_ssh_agent_mount(ws: Workspace) -> dict | None:
    ssh_agent = ws.grant.ssh_agent
    if ssh_agent is None:
        return None
    if not ssh_agent.is_socket():
        raise CommandError(f"ssh_agent {ssh_agent} of workspace {ws.name} is not a socket")
    return _build_bind_mount(ssh_agent, _SSH_AGENT_TARGET)


def _build_dind_mount(ws: Workspace, dind_root: Path | None) -> dict:
    if dind_root is None:
        raise CommandError(
            f"workspace {ws.name} has the feature {DindFeature.name}, but {TRUST_FILE_NAME}"
            " has no dind_root"
        )
    dind_dir = dind_root / ws.name
    if not dind_dir.is_dir():
        raise CommandError(
            f"{dind_dir} does not exist. Start the dind of workspace {ws.name} on the host first."
        )
    return _build_bind_mount(dind_dir, _DIND_TARGET)


def _build_proxy_service(ws: Workspace, upstreams: tuple[Upstream, ...]) -> dict:
    # An upstream becomes a host name in the network of the project.
    names = [upstream.name for upstream in upstreams]
    clashing = sorted({_BOX_SERVICE, _PROXY_SERVICE} & set(names))
    if clashing:
        raise CommandError(
            f"upstreams must not have the name of a service of normalbox: {', '.join(clashing)}"
        )
    secret_mounts = [
        _build_bind_mount(upstream.secret_path, proxy.secret_target(upstream), read_only=True)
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
            _build_bind_mount(proxy_config_path(ws), proxy.CONFIG_TARGET, read_only=True),
            _build_bind_mount(proxy.SCRIPT_SOURCE, proxy.SCRIPT_TARGET, read_only=True),
            *secret_mounts,
        ],
        "networks": {"default": {"aliases": names}},
    }


def build_plan_draft(
    ws: Workspace,
    config: Config,
    *,
    workspace_dependencies: DependencySet,
    trust: Trust,
    port: int,
) -> PlanDraft:
    """Returns the draft of the plan of the Compose project of a run of `ws`.

    `workspace_dependencies` holds the features and the integrations of the
    run. The editor installs the extensions of these integrations and the
    extensions in the flavor of `ws`. The container gets the contributions of
    the container recipes of these features.

    `trust` gives `home`, the directory on the host that holds the shared
    files of the person, such as `.gitconfig`, and `dind_root`, the
    directory on the host that holds 1 directory of dind for each workspace.
    The editor is published on 127.0.0.1:`port`. The call issues a new proxy
    token and reads the secrets of the requested upstreams to check them,
    but uses no network and changes no file.

    Raises CommandError in the following cases:
    - env of `config` sets a name in RESERVED_ENV_NAMES, or a name that a
      feature of the registry reserved, even a feature that the run does not
      use.
    - `config` requests an upstream that the grant of `ws` does not have, or
      the proxy cannot be configured for an upstream.
    - The ssh-agent of the grant is not a socket.
    - `workspace_dependencies` has dind, and `dind_root` is None or the
      directory of the dind of `ws` does not exist.
    - The container recipe of a feature sets an environment variable that
      the feature did not reserve.
    - The container recipe of a feature sets a name of an environment
      variable or of a volume that the host tools or another feature set.
    """
    _check_env_names(
        config, {entry.env_name for entry in workspace_dependencies.registry.env_ledger.values()}
    )
    warnings: list[str] = []
    container_home = f"/home/{config.user}"
    run_paths = RunPaths(
        container_root=ws.container_root, container_home=container_home, host_home=trust.home
    )
    host_env = {
        _WORKSPACE_VAR: ws.container_root,
        _EDITOR_PORT_VAR: str(EDITOR_PORT),
        _EXTENSIONS_VAR: " ".join(
            collect_vscode_extensions(
                workspace_dependencies.integrations, ws.grant.flavor.configurations
            )
        ),
    }
    # FIXME: Remove old servers from the volume of the server. A run with a
    # new commit makes the box download a new server, and the old ones stay.
    named_volumes = {
        f"{ws.project}-vscode-cli": f"{container_home}/.vscode/cli",
        f"{ws.project}-vscode-server": f"{container_home}/.vscode-server",
    }
    feature_mounts = []
    host_directories = []
    for feature in workspace_dependencies.features:
        recipe = feature.container_recipe()
        if recipe is None:
            continue
        contribution = recipe.contribute(run_paths)
        feature_env = _resolve_env(
            feature.name, contribution.env, workspace_dependencies.registry.env_ledger
        )
        feature_volumes = {
            f"{ws.project}-{name}": target for name, target in contribution.volumes.items()
        }
        _check_not_already_set(
            feature.name,
            contributed_names=feature_env.keys(),
            existing_names=RESERVED_ENV_NAMES,
        )
        _check_not_already_set(
            feature.name,
            contributed_names=feature_volumes.keys(),
            existing_names=named_volumes.keys(),
        )
        host_env.update(feature_env)
        named_volumes.update(feature_volumes)
        feature_mounts.extend(
            _build_bind_mount(mount.source, mount.target, read_only=mount.read_only)
            for mount in contribution.bind_mounts
        )
        host_directories.extend(contribution.host_directories)
        warnings.extend(contribution.warnings)
    volumes = [
        _build_bind_mount(ws.root, ws.container_root),
        _build_bind_mount(ws.token_path, _TOKEN_TARGET, read_only=True),
        *(_build_volume_mount(name=name, target=target) for name, target in named_volumes.items()),
    ]
    if Path(_TIMEZONE_FILE).is_file():
        volumes.append(_build_bind_mount(Path(_TIMEZONE_FILE), _TIMEZONE_FILE, read_only=True))
    volumes.extend(feature_mounts)

    host_home = trust.home
    if host_home is None:
        warnings.append(
            f"{TRUST_FILE_NAME} has no home, so .gitconfig and SSH host keys are not shared"
        )
    else:
        volumes.extend(_build_home_mounts(host_home, container_home))

    ssh_agent_mount = _build_ssh_agent_mount(ws)
    if ssh_agent_mount is None:
        warnings.append(
            f"{TRUST_FILE_NAME} gives workspace {ws.name} no ssh_agent, so git push over SSH fails"
        )
    else:
        volumes.append(ssh_agent_mount)
        host_env[_SSH_AUTH_SOCK_VAR] = _SSH_AGENT_TARGET

    if DindFeature.name in workspace_dependencies.feature_names:
        volumes.append(_build_dind_mount(ws, trust.dind_root))
        host_env[_DOCKER_HOST_VAR] = f"unix://{_DIND_TARGET}/docker.sock"

    box: dict = {
        "image": image_name(ws),
        "init": True,
        "user": config.user,
        "working_dir": ws.container_root,
        "security_opt": [f"seccomp={seccomp_profile_path(ws)}"],
        "ports": [f"127.0.0.1:{port}:{EDITOR_PORT}"],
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
        services[_PROXY_SERVICE] = _build_proxy_service(ws, upstreams)
        proxy_token = tokens.generate_token()
        proxy_config = proxy.build_config(upstreams, proxy_token)
        box["depends_on"] = [_PROXY_SERVICE]

    box["environment"] = {**_build_workspace_env(config, proxy_token), **host_env}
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


def write_plan(ws: Workspace, plan: ProjectPlan) -> Path:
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
        seccomp_profile_path(ws), json.dumps(plan.seccomp_profile), mode=PRIVATE_FILE_MODE
    )
    if plan.proxy_config is None:
        proxy_config_path(ws).unlink(missing_ok=True)
    else:
        write_atomically(proxy_config_path(ws), plan.proxy_config, mode=PRIVATE_FILE_MODE)
    compose_file = compose_file_path(ws)
    write_atomically(
        compose_file,
        _escape_interpolation(json.dumps(plan.document, indent=2)),
        mode=PRIVATE_FILE_MODE,
    )
    return compose_file


def remove_plan_files(ws: Workspace) -> None:
    """Removes the files that `write_plan` wrote, if they exist."""
    for path in (compose_file_path(ws), proxy_config_path(ws), seccomp_profile_path(ws)):
        path.unlink(missing_ok=True)
