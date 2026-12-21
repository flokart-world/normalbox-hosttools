"""Builds the Compose project of a workspace.

The mounts, capabilities and devices of the services of the project come only
from this module and from the features of the host. A workspace cannot add a
mount, a capability or a device, because a container on the rootful daemon
could then reach the host. No service of the project publishes a port or has
a capability that Docker does not keep by default. The containers that load
the egress limits are not services of the project, and they have NET_ADMIN.
"""

import contextlib
import copy
import json
import os
import shutil
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass, replace
from pathlib import Path
from typing import assert_never

from . import callback_relay, credential_proxy, seccomp, shared_images, sidecar_containers, tokens
from .app_gateway import proxy as app_gateway_proxy
from .cdi_device_name import CdiDeviceName
from .container_runtime import CONTAINER_RUNTIME
from .credential_proxy.certificates import SiteCredentialSet, issue_certificates
from .docker_client import DockerClient
from .errors import CommandError
from .features.base import (
    App,
    BindMount,
    DependencySet,
    EnvEntry,
    EnvHandle,
    RecipeSpec,
    Worker,
    WorkspaceVolumeMount,
)
from .files import PRIVATE_FILE_MODE, make_private_directory, write_atomically
from .guest_config import (
    GUEST_CONFIG_FILE_NAME,
    GuestConfig,
    UpstreamProxyToken,
    WorkspaceProxyToken,
)
from .images import image_name
from .trust import Trust, Upstream, UpstreamAccess
from .workspace import WORKSPACE_DIR_VAR, Workspace

APP_PORT = 8000
COMPOSE_FILE_NAME = "compose.json"
CREDENTIAL_PROXY_CONFIG_FILE_NAME = "proxy.conf"
CA_CERTIFICATE_FILE_NAME = "ca.crt"
SITE_CERTIFICATES_DIR_NAME = "tls"
SECCOMP_PROFILE_FILE_NAME = "seccomp.json"
FEATURE_RUNTIME_ROOT_NAME = "features"

# The name of an upstream becomes a host name in the network of the project,
# and so does the name of a service. The name of an upstream cannot contain
# `_` (entry_names.py), so an upstream cannot take a name that starts with
# this prefix.
_SERVICE_PREFIX = "reserved_"
BOX_SERVICE = f"{_SERVICE_PREFIX}box"
NETWORK_HOLDER_SERVICE = f"{_SERVICE_PREFIX}network-holder"
CREDENTIAL_PROXY_SERVICE = f"{_SERVICE_PREFIX}credential-proxy"
APP_GATEWAY_PROXY_SERVICE = f"{_SERVICE_PREFIX}app-gateway-proxy"
# A new /tmp at each start of the box removes the files of the previous run,
# such as the sockets of programs that stopped. Docker 29.10.1 mounted a tmpfs
# with noexec when the options did not include exec, but tests in the box write
# stub programs into a temporary directory and run them.
_BOX_TMPFS = "/tmp:size=2g,mode=1777,exec"
_TOKEN_TARGET = "/run/normalbox/token"
_CA_CERTIFICATE_TARGET = "/run/normalbox/ca.crt"
_PUBLIC_FILE_MODE = 0o644
_TIMEZONE_FILE = "/etc/timezone"

_WORKSPACE_VAR = "NORMALBOX_WORKSPACE"
_APP_PORT_VAR = "NORMALBOX_APP_PORT"

# A name is reserved even in a run that does not set it, so that the
# validity of a config.yaml does not depend on the grants of the host.
RESERVED_ENV_NAMES = frozenset(
    {
        _WORKSPACE_VAR,
        WORKSPACE_DIR_VAR,
        _APP_PORT_VAR,
    }
)


@dataclass(frozen=True, kw_only=True)
class ProjectPlan:
    """What a run of a workspace writes, creates and reports before it starts the containers.

    `document` holds the values as the containers must get them, without the escape of Compose.

    `intercept_tls` holds the certificate of the CA, which the box mounts,
    and the certificates and the private keys of the intercepted hosts,
    which the credential proxy mounts.
    `host_directories` must exist on the host before the project starts.
    `writable_bind_sources` are the paths of the host that the box mounts
    and can write.
    `feature_runtime_dirs` must exist before the workers start, with a mode
    that gives access only to the Unix user of the host. `workers` must run
    in the supervisor before the project starts.
    """

    document: dict
    seccomp_profile: dict
    credential_proxy_config: str | None
    intercept_tls: SiteCredentialSet | None
    host_directories: tuple[Path, ...]
    writable_bind_sources: tuple[Path, ...]
    feature_runtime_dirs: tuple[Path, ...]
    workers: tuple[Worker, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class PlanDraft:
    """A plan that does not yet name the images of the services other than the box.

    Selecting the image of the credential proxy needs the network, and the
    images of the network holder and of the proxy of the app gateway need a
    build. So a later step names these images, and a mistake in the
    configuration is reported without that step.
    """

    # The plan is private, because its document cannot start the containers.
    _plan: ProjectPlan

    # TODO: Let the draft hold, for each service, how the service gets its
    # image, and let this function take no image. The parameters name each
    # kind of service that gets its image late. So a new such service
    # changes the definition of the service, this function and its caller.
    def finish(
        self,
        *,
        select_nginx_image: Callable[[], str],
        network_holder_image_id: str,
        app_gateway_proxy_image_id: str,
    ) -> ProjectPlan:
        document = copy.deepcopy(self._plan.document)
        services = document["services"]
        services[NETWORK_HOLDER_SERVICE]["image"] = network_holder_image_id
        services[APP_GATEWAY_PROXY_SERVICE]["image"] = app_gateway_proxy_image_id
        if CREDENTIAL_PROXY_SERVICE in services:
            services[CREDENTIAL_PROXY_SERVICE]["image"] = select_nginx_image()
        return replace(self._plan, document=document)


def compose_file_path(ws: Workspace) -> Path:
    return ws.runtime_dir / COMPOSE_FILE_NAME


def credential_proxy_config_path(ws: Workspace) -> Path:
    return ws.runtime_dir / CREDENTIAL_PROXY_CONFIG_FILE_NAME


def seccomp_profile_path(ws: Workspace) -> Path:
    return ws.runtime_dir / SECCOMP_PROFILE_FILE_NAME


def ca_certificate_path(ws: Workspace) -> Path:
    return ws.runtime_dir / CA_CERTIFICATE_FILE_NAME


def site_certificates_dir(ws: Workspace) -> Path:
    return ws.runtime_dir / SITE_CERTIFICATES_DIR_NAME


def feature_runtime_root(ws: Workspace) -> Path:
    """Returns the directory that holds the runtime directory of each feature."""
    return ws.runtime_dir / FEATURE_RUNTIME_ROOT_NAME


def _build_bind_mount(*, source: Path, target: str, read_only: bool = False) -> dict:
    mount = {"type": "bind", "source": os.fspath(source), "target": target}
    if read_only:
        mount["read_only"] = True
    return mount


def _build_cdi_device(name: CdiDeviceName) -> dict:
    # The short form `<source>:<target>:<permissions>` splits a name of CDI
    # that has ':', such as `nvidia.com/gpu=0:1`, so the device takes the long
    # form.
    #
    # XXX: The specification of Compose describes a device of CDI only in the
    # short form. Compose requests a device of CDI in the long form only when
    # the target is the same as the source, and it does not document this.
    #
    #   compose-spec 2109aa2    container_spec.md, "devices"
    #   Docker Compose v5.8.1   pkg/compose/create.go
    #                             getDeployResources
    return {"source": name.value, "target": name.value}


def _build_volume_mount(*, name: str, target: str) -> dict:
    return {"type": "volume", "source": name, "target": target}


def _resolve_env(
    env: Mapping[EnvHandle, str], *, feature_name: str, env_ledger: Mapping[EnvHandle, EnvEntry]
) -> dict[str, str]:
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
    clashing = sorted(contributed_names & existing_names)
    if clashing:
        raise CommandError(
            f"feature {feature_name} sets names that are already set: " + ", ".join(clashing)
        )


def _check_env_names(feature_env_names: Set[str], *, config: GuestConfig) -> None:
    reserved = sorted((RESERVED_ENV_NAMES | feature_env_names) & config.env.keys())
    if reserved:
        raise CommandError(
            f"env of {GUEST_CONFIG_FILE_NAME} must not set the names that the host tools set: "
            + ", ".join(reserved)
        )


def _build_workspace_env(
    *, config: GuestConfig, proxy_tokens: credential_proxy.ProxyTokenSet | None
) -> dict[str, str]:
    env = {}
    for name, value in config.env.items():
        match value:
            case str():
                env[name] = value
            # parse_guest_config rejects a proxy token without upstreams.
            case WorkspaceProxyToken():
                assert proxy_tokens is not None
                env[name] = proxy_tokens.workspace
            case UpstreamProxyToken(upstream=upstream):
                assert proxy_tokens is not None
                env[name] = proxy_tokens.upstreams[upstream]
            case _:
                assert_never(value)
    return env


def _generate_proxy_tokens(config: GuestConfig) -> credential_proxy.ProxyTokenSet:
    """Returns new proxy tokens, with a token for each upstream that `env` of `config` names."""
    upstream_names = sorted(
        {value.upstream for value in config.env.values() if isinstance(value, UpstreamProxyToken)}
    )
    return credential_proxy.ProxyTokenSet(
        workspace=tokens.generate_token(),
        upstreams={name: tokens.generate_token() for name in upstream_names},
    )


def _build_credential_proxy_service(*, ws: Workspace, upstreams: tuple[Upstream, ...]) -> dict:
    hosts = credential_proxy.proxy_hosts(upstreams)
    secret_mounts = [
        _build_bind_mount(
            source=upstream.secret_path,
            target=credential_proxy.secret_target(upstream),
            read_only=True,
        )
        for upstream in upstreams
    ]
    return {
        "command": credential_proxy.COMMAND,
        # The secret files can be read only by the Unix user of the host (trust.py).
        "user": f"{os.getuid()}:{os.getgid()}",
        "runtime": CONTAINER_RUNTIME,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges"],
        "tmpfs": [
            f"{path}:uid={os.getuid()},gid={os.getgid()},mode=0700"
            for path in credential_proxy.WRITABLE_DIRS
        ],
        "volumes": [
            _build_bind_mount(
                source=credential_proxy_config_path(ws),
                target=credential_proxy.CONFIG_TARGET,
                read_only=True,
            ),
            _build_bind_mount(
                source=credential_proxy.SCRIPT_DIR_SOURCE,
                target=credential_proxy.SCRIPT_DIR_TARGET,
                read_only=True,
            ),
            *secret_mounts,
            *(
                [
                    _build_bind_mount(
                        source=site_certificates_dir(ws),
                        target=credential_proxy.TLS_DIR_TARGET,
                        read_only=True,
                    )
                ]
                if hosts.intercepted_hosts
                else []
            ),
        ],
        "networks": {"default": {"aliases": hosts.aliases()}},
    }


def _check_app_host(upstreams: tuple[Upstream, ...], *, app_host: str) -> None:
    # The network holder has the host name of the app as an alias, and the
    # credential proxy has the host of each intercepting upstream. The same
    # alias on both would make the DNS server of Docker give either container.
    for upstream in upstreams:
        if upstream.access is UpstreamAccess.INTERCEPT and str(upstream.url.host) == app_host:
            raise CommandError(
                f"upstream {upstream.name} intercepts the host {app_host},"
                " which is the host name of the app"
            )


def _build_network_holder_service(*, app_host: str) -> dict:
    return {
        "command": list(shared_images.IDLE_COMMAND),
        "init": True,
        "user": shared_images.NOBODY_USER,
        "runtime": CONTAINER_RUNTIME,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges"],
        "read_only": True,
        # A program in the box that waits for a callback on port 0 gets a port
        # in the range of the callback ports. Claude Code 2.1.337 calls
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
        # The proxy of the app gateway resolves the host name of the app
        # with the DNS server of Docker, and the box listens in the network
        # namespace of the network holder.
        "networks": {"default": {"aliases": [app_host]}},
    }


def build_plan_draft(
    *,
    ws: Workspace,
    config: GuestConfig,
    workspace_dependency_set: DependencySet,
    app: App,
    trust: Trust,
    docker_client: DockerClient,
    warn: Callable[[str], None],
) -> PlanDraft:
    """Returns the draft of the plan of the Compose project of a run of `ws`.

    The ledger of the global scoped features of `trust` holds the handles of
    all these features, including the features outside
    `workspace_dependency_set`, because the names of all of them are
    reserved against config.yaml in every run.
    The call issues new proxy tokens and reads the secrets of the requested
    upstreams to check them, but uses no network. It issues the
    certificates of the intercepted hosts with openssl in a temporary
    directory, and changes no other file.
    """
    env_ledger = trust.global_scoped_feature_registry.env_ledger
    _check_env_names(
        {entry.env_name for entry in env_ledger.values()},
        config=config,
    )
    warnings: list[str] = []
    host_env = {
        _WORKSPACE_VAR: ws.container_root,
        WORKSPACE_DIR_VAR: ws.container_root,
        _APP_PORT_VAR: str(APP_PORT),
    }
    volume_mounts_by_docker_name: dict[str, WorkspaceVolumeMount] = {}
    feature_bind_mounts: list[BindMount] = []
    cdi_devices: list[CdiDeviceName] = []
    host_directories = []
    feature_runtime_dirs = []
    workers = []
    for feature in workspace_dependency_set.features:
        recipe = feature.container_recipe()
        if recipe is None:
            continue
        feature_runtime_dir = feature_runtime_root(ws) / feature.name
        contribution = recipe.contribute(
            RecipeSpec(
                workspace_name=ws.name,
                container_root=ws.container_root,
                container_home=f"/home/{config.user}",
                runtime_dir=feature_runtime_dir,
                warn=warn,
                integrations=workspace_dependency_set.integrations,
                docker_client=docker_client,
            )
        )
        feature_env = _resolve_env(
            contribution.env,
            feature_name=feature.name,
            env_ledger=env_ledger,
        )
        _check_names_not_already_set(
            feature_env.keys(),
            feature_name=feature.name,
            existing_names=RESERVED_ENV_NAMES,
        )
        host_env.update(feature_env)
        for feature_mount in contribution.mounts:
            match feature_mount:
                case BindMount():
                    feature_bind_mounts.append(feature_mount)
                case WorkspaceVolumeMount():
                    docker_name = ws.docker_feature_volume_name(
                        feature_name=feature.name, volume_name=feature_mount.name
                    )
                    volume_mounts_by_docker_name[docker_name] = feature_mount
                case _:
                    assert_never(feature_mount)
        cdi_devices.extend(contribution.cdi_devices)
        host_directories.extend(contribution.host_directories)
        feature_runtime_dirs.append(feature_runtime_dir)
        workers.extend(contribution.workers)
        warnings.extend(contribution.warnings)
    bind_mounts = [
        BindMount(source=ws.root, target=ws.container_root),
        BindMount(source=ws.token_path, target=_TOKEN_TARGET, read_only=True),
    ]
    if Path(_TIMEZONE_FILE).is_file():
        bind_mounts.append(
            BindMount(source=Path(_TIMEZONE_FILE), target=_TIMEZONE_FILE, read_only=True)
        )
    bind_mounts.extend(feature_bind_mounts)
    # FIXME: Reject 2 mounts that have the same target. Compose keeps only the
    # later one of them and reports nothing, so a mount of a feature can
    # replace a mount that precedes it in this list.
    #
    #   compose-go v2.10.2   override/uncity.go
    #                          enforceUnicity, volumeIndexer
    volumes = [
        *(
            _build_bind_mount(source=mount.source, target=mount.target, read_only=mount.read_only)
            for mount in bind_mounts
        ),
        *(
            _build_volume_mount(name=name, target=volume_mount.target)
            for name, volume_mount in volume_mounts_by_docker_name.items()
        ),
    ]

    box: dict = {
        "image": image_name(ws),
        "labels": sidecar_containers.build_non_sidecar_labels(),
        "command": list(app.command()),
        "init": True,
        "user": config.user,
        "working_dir": ws.container_root,
        "runtime": CONTAINER_RUNTIME,
        "security_opt": [f"seccomp={seccomp_profile_path(ws)}"],
        "volumes": volumes,
        "tmpfs": [_BOX_TMPFS],
        "cap_drop": [
            # A packet socket needs NET_RAW, and it sends a frame without
            # the rules of the egress limits of the box.
            "NET_RAW",
            # The audit log that this capability lets a program write is
            # also the audit log of the host.
            "AUDIT_WRITE",
        ],
        # The network namespace of the box belongs to the network holder, so
        # that the egress limits are in the namespace before the box starts.
        "network_mode": f"service:{NETWORK_HOLDER_SERVICE}",
        "depends_on": [NETWORK_HOLDER_SERVICE],
    }
    if ws.grant.flavor.shm_size is not None:
        box["shm_size"] = ws.grant.flavor.shm_size
    if cdi_devices:
        box["devices"] = [_build_cdi_device(name) for name in cdi_devices]
    services = {
        BOX_SERVICE: box,
        NETWORK_HOLDER_SERVICE: _build_network_holder_service(app_host=ws.app_host),
        APP_GATEWAY_PROXY_SERVICE: app_gateway_proxy.build_compose_service(),
    }

    upstreams = ws.grant.select_upstreams(config.upstreams)
    proxy_tokens = None
    credential_proxy_config = None
    intercept_tls = None
    if upstreams:
        proxy_tokens = _generate_proxy_tokens(config)
        credential_proxy_config = credential_proxy.build_config(
            upstreams=upstreams, proxy_tokens=proxy_tokens
        )
        _check_app_host(upstreams, app_host=ws.app_host)
        intercepted_hosts = credential_proxy.proxy_hosts(upstreams).intercepted_hosts
        if intercepted_hosts:
            intercept_tls = issue_certificates(hosts=intercepted_hosts)
            box["volumes"].append(
                _build_bind_mount(
                    source=ca_certificate_path(ws), target=_CA_CERTIFICATE_TARGET, read_only=True
                )
            )
        services[CREDENTIAL_PROXY_SERVICE] = _build_credential_proxy_service(
            ws=ws, upstreams=upstreams
        )
        box["depends_on"].append(CREDENTIAL_PROXY_SERVICE)

    box["environment"] = {
        **_build_workspace_env(config=config, proxy_tokens=proxy_tokens),
        **host_env,
    }
    document = {
        "name": ws.project,
        "services": services,
        "volumes": {
            name: {"name": name, "external": True} if volume_mount.external else {"name": name}
            for name, volume_mount in volume_mounts_by_docker_name.items()
        },
    }
    return PlanDraft(
        ProjectPlan(
            document=document,
            seccomp_profile=seccomp.build_box_profile(),
            credential_proxy_config=credential_proxy_config,
            intercept_tls=intercept_tls,
            host_directories=tuple(host_directories),
            writable_bind_sources=tuple(
                mount.source for mount in bind_mounts if not mount.read_only
            ),
            feature_runtime_dirs=tuple(feature_runtime_dirs),
            workers=tuple(workers),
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


def _remove_certificates(ws: Workspace) -> None:
    ca_certificate_path(ws).unlink(missing_ok=True)
    with contextlib.suppress(FileNotFoundError):
        shutil.rmtree(site_certificates_dir(ws))


def _write_certificates(intercept_tls: SiteCredentialSet | None, *, ws: Workspace) -> None:
    # The hosts of the previous run can differ, so no file of it stays.
    _remove_certificates(ws)
    if intercept_tls is None:
        return
    # The certificate of the CA is public, and the user of the box can
    # differ from the Unix user of the host.
    write_atomically(
        intercept_tls.ca_certificate, path=ca_certificate_path(ws), mode=_PUBLIC_FILE_MODE
    )
    directory = site_certificates_dir(ws)
    make_private_directory(directory)
    for host, certificate_and_key in intercept_tls.sites.items():
        write_atomically(
            certificate_and_key.certificate,
            path=directory / credential_proxy.certificate_file_name(host),
            mode=PRIVATE_FILE_MODE,
        )
        write_atomically(
            certificate_and_key.key,
            path=directory / credential_proxy.key_file_name(host),
            mode=PRIVATE_FILE_MODE,
        )


def write_plan(plan: ProjectPlan, *, ws: Workspace) -> Path:
    """Writes the files of `plan` in the runtime directory of `ws`.

    Also creates the host directories of `plan`. Returns the path of the
    Compose file. The Compose file and the configuration of the credential
    proxy hold the proxy token, so only the owner can read the files.
    """
    # The source of a bind mount must exist. normalbox creates it, so that
    # the Unix user of the host and not the daemon owns it.
    for directory in plan.host_directories:
        directory.mkdir(parents=True, exist_ok=True)
    make_private_directory(ws.runtime_dir)
    write_atomically(
        json.dumps(plan.seccomp_profile), path=seccomp_profile_path(ws), mode=PRIVATE_FILE_MODE
    )
    if plan.credential_proxy_config is None:
        credential_proxy_config_path(ws).unlink(missing_ok=True)
    else:
        write_atomically(
            plan.credential_proxy_config,
            path=credential_proxy_config_path(ws),
            mode=PRIVATE_FILE_MODE,
        )
    _write_certificates(plan.intercept_tls, ws=ws)
    compose_file = compose_file_path(ws)
    write_atomically(
        _escape_interpolation(json.dumps(plan.document, indent=2)),
        path=compose_file,
        mode=PRIVATE_FILE_MODE,
    )
    return compose_file


def remove_plan_files(ws: Workspace) -> None:
    for path in (compose_file_path(ws), credential_proxy_config_path(ws), seccomp_profile_path(ws)):
        path.unlink(missing_ok=True)
    _remove_certificates(ws)
