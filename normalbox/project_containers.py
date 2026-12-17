"""Runs the containers of the Compose project of a workspace."""

import ipaddress
import json
from collections.abc import Sequence

from . import box_egress
from .app_endpoint import APP_URL_PORT
from .app_gateway.proxy import rules as app_gateway_proxy_rules
from .commands import SHORT_COMMAND_TIMEOUT_IN_SECONDS, UNWRITABLE_CWD
from .compose import (
    APP_GATEWAY_PROXY_SERVICE,
    APP_PORT,
    BOX_SERVICE,
    CREDENTIAL_PROXY_SERVICE,
    NETWORK_HOLDER_SERVICE,
    ProjectPlan,
    write_plan,
)
from .docker_client import DockerClient
from .errors import CommandError
from .nftables import DestinationPortTranslation
from .workspace import Workspace
from .writable_bind_sources import check_writable_bind_source

# Compose puts this label also on each network of a project, so the label
# finds the networks that no container uses (Docker Compose v5.8.1).
_COMPOSE_PROJECT_LABEL = "com.docker.compose.project"


def _build_compose_arguments(ws: Workspace, arguments: Sequence[str]) -> list[str]:
    # Without -f, Compose finds the containers by the name of the project.
    # On Docker Compose v5.8.0, ps, exec and down did so after the Compose
    # file of the project was removed.
    return ["compose", "-p", ws.project, *arguments]


def _run_compose(
    ws: Workspace,
    arguments: Sequence[str],
    *,
    docker_client: DockerClient,
    timeout_in_seconds: float | None = None,
) -> None:
    docker_client.run(
        _build_compose_arguments(ws, arguments),
        cwd=UNWRITABLE_CWD,
        timeout_in_seconds=timeout_in_seconds,
    )


def _capture_compose(
    ws: Workspace,
    arguments: Sequence[str],
    *,
    docker_client: DockerClient,
    timeout_in_seconds: float,
) -> str:
    return docker_client.capture(
        _build_compose_arguments(ws, arguments),
        cwd=UNWRITABLE_CWD,
        timeout_in_seconds=timeout_in_seconds,
    )


def _running_service_id(ws: Workspace, *, service: str, docker_client: DockerClient) -> str | None:
    output = _capture_compose(
        ws,
        ["ps", "-q", "--status", "running", service],
        docker_client=docker_client,
        timeout_in_seconds=SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    return output.strip() or None


def _require_service_id(
    ws: Workspace, *, service: str, description: str, docker_client: DockerClient
) -> str:
    """Returns the ID of the running container of `service`.

    Raises CommandError that names the container as `description` when no
    such container runs.
    """
    container_id = _running_service_id(ws, service=service, docker_client=docker_client)
    if container_id is None:
        raise CommandError(f"{description} does not run")
    return container_id


def _require_network_holder_id(ws: Workspace, *, docker_client: DockerClient) -> str:
    return _require_service_id(
        ws,
        service=NETWORK_HOLDER_SERVICE,
        description="the network holder",
        docker_client=docker_client,
    )


def _require_app_gateway_proxy_id(ws: Workspace, *, docker_client: DockerClient) -> str:
    return _require_service_id(
        ws,
        service=APP_GATEWAY_PROXY_SERVICE,
        description="the proxy of the app gateway",
        docker_client=docker_client,
    )


def _inspect_ip_address(container_id: str, *, docker_client: DockerClient) -> ipaddress.IPv4Address:
    """Returns the address of the container `container_id` in the network of the project."""
    networks_json = docker_client.capture(
        [
            "inspect",
            "--format",
            "{{json .NetworkSettings.Networks}}",
            "--",
            container_id,
        ],
        timeout_in_seconds=SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    try:
        networks = json.loads(networks_json)
        # The project has 1 network.
        (network,) = networks.values()
        # Docker gives an IPv6 address in another field.
        return ipaddress.IPv4Address(network["IPAddress"])
    except (ValueError, KeyError):
        raise CommandError(
            f"Docker did not give 1 address of the container {container_id}:"
            f" {networks_json.strip()}"
        ) from None


def start(
    ws: Workspace, *, plan: ProjectPlan, egress_image_id: str, docker_client: DockerClient
) -> None:
    """Starts the containers of `plan`.

    Loads the rules of nftables into the namespace of the box and into the
    namespace of the proxy of the app gateway before the box starts.
    """
    compose_file = write_plan(plan, ws=ws)
    for source in plan.writable_bind_sources:
        check_writable_bind_source(source)
    up_arguments = ["-f", str(compose_file), "up", "-d", "--remove-orphans"]
    # The limits must be in the network namespace before the box starts, and
    # they name the address of the credential proxy.
    has_credential_proxy = plan.credential_proxy_config is not None
    services_before_box = [
        NETWORK_HOLDER_SERVICE,
        APP_GATEWAY_PROXY_SERVICE,
        *([CREDENTIAL_PROXY_SERVICE] if has_credential_proxy else []),
    ]
    _run_compose(ws, [*up_arguments, *services_before_box], docker_client=docker_client)
    network_holder_id = _require_network_holder_id(ws, docker_client=docker_client)
    app_gateway_proxy_rules.load(
        container=_require_app_gateway_proxy_id(ws, docker_client=docker_client),
        image=egress_image_id,
        app_port_translation=DestinationPortTranslation(
            # The box listens in the network namespace of the network holder.
            address=_inspect_ip_address(network_holder_id, docker_client=docker_client),
            requested_port=APP_URL_PORT,
            target_port=APP_PORT,
        ),
        docker_client=docker_client,
        timeout_in_seconds=SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    allowed_addresses = []
    if has_credential_proxy:
        credential_proxy_id = _require_service_id(
            ws,
            service=CREDENTIAL_PROXY_SERVICE,
            description="the credential proxy",
            docker_client=docker_client,
        )
        allowed_addresses.append(
            _inspect_ip_address(credential_proxy_id, docker_client=docker_client)
        )
    box_egress.restrict(
        container=network_holder_id,
        image=egress_image_id,
        allowed_addresses=allowed_addresses,
        docker_client=docker_client,
        timeout_in_seconds=SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    _run_compose(ws, up_arguments, docker_client=docker_client)


def is_box_running(ws: Workspace, *, docker_client: DockerClient) -> bool:
    return _running_service_id(ws, service=BOX_SERVICE, docker_client=docker_client) is not None


def require_box_id(ws: Workspace, *, docker_client: DockerClient) -> str:
    """Returns the ID of the running box of `ws`.

    Raises CommandError when the box does not run.
    """
    return _require_service_id(
        ws, service=BOX_SERVICE, description="the box", docker_client=docker_client
    )


def inspect_app_gateway_proxy_ip_address(
    ws: Workspace, *, docker_client: DockerClient
) -> ipaddress.IPv4Address:
    """Returns the address of the running proxy of the app gateway of `ws`.

    The address is in the network of the project. Raises CommandError when
    the proxy does not run, or when Docker does not give 1 address.
    """
    return _inspect_ip_address(
        _require_app_gateway_proxy_id(ws, docker_client=docker_client), docker_client=docker_client
    )


def read_box_log(ws: Workspace, *, docker_client: DockerClient) -> str:
    """Returns what the box of `ws` has printed."""
    return _capture_compose(
        ws,
        ["logs", "--no-color", BOX_SERVICE],
        docker_client=docker_client,
        timeout_in_seconds=SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )


def run_in_box(
    ws: Workspace,
    command: Sequence[str],
    *,
    docker_client: DockerClient,
    timeout_in_seconds: float,
) -> None:
    """Runs `command` in the running box of `ws`, and does not show its output.

    Raises CommandError when the command fails or does not end in
    `timeout_in_seconds`.
    """
    _capture_compose(
        ws,
        ["exec", "-T", BOX_SERVICE, *command],
        docker_client=docker_client,
        timeout_in_seconds=timeout_in_seconds,
    )


def has_containers(ws: Workspace, *, docker_client: DockerClient) -> bool:
    """Returns whether the project of `ws` has a container, including a stopped one."""
    containers = _capture_compose(
        ws,
        ["ps", "-a", "-q"],
        docker_client=docker_client,
        timeout_in_seconds=SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    return bool(containers.strip())


def _has_containers_or_networks(ws: Workspace, *, docker_client: DockerClient) -> bool:
    """Returns whether the project of `ws` has a container or a network."""
    # Containers and networks are what `docker compose down` removes without
    # `-v` and `--rmi` (https://docs.docker.com/reference/cli/docker/compose/down/).
    label_filter = f"label={_COMPOSE_PROJECT_LABEL}={ws.project}"
    for arguments in (
        ["ps", "-a", "-q", "--filter", label_filter],
        ["network", "ls", "-q", "--filter", label_filter],
    ):
        output = docker_client.capture(
            arguments, timeout_in_seconds=SHORT_COMMAND_TIMEOUT_IN_SECONDS
        )
        if output.strip():
            return True
    return False


def remove(ws: Workspace, *, docker_client: DockerClient, timeout_in_seconds: float) -> None:
    """Removes the containers and the networks of the project of `ws`.

    Succeeds when the project has none.
    """
    # Compose warns when `down` finds nothing to remove (Docker Compose
    # v5.8.1). A cleanup after a failed start can find nothing, and the
    # warning there misleads the user who looks for the cause of the failure.
    try:
        has_containers_or_networks = _has_containers_or_networks(ws, docker_client=docker_client)
    except CommandError:
        # The check exists only to prevent the warning, so `down` runs also
        # when the check fails. `down` then reports the failure of Docker.
        has_containers_or_networks = True
    if has_containers_or_networks:
        _run_compose(
            ws,
            ["down", "--remove-orphans"],
            docker_client=docker_client,
            timeout_in_seconds=timeout_in_seconds,
        )
