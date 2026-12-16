"""Runs the containers of the Compose project of a workspace."""

import ipaddress
import json
from collections.abc import Sequence

from . import box_egress
from .app_endpoint import APP_URL_PORT
from .app_gateway.proxy import rules as app_gateway_proxy_rules
from .commands import (
    SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    capture_checked,
    capture_compose,
    compose_project_has_containers_or_networks,
    run_compose,
)
from .compose import (
    APP_GATEWAY_PROXY_SERVICE,
    APP_PORT,
    BOX_SERVICE,
    CREDENTIAL_PROXY_SERVICE,
    NETWORK_HOLDER_SERVICE,
    ProjectPlan,
    write_plan,
)
from .errors import CommandError
from .nftables import DestinationPortTranslation
from .workspace import Workspace
from .writable_bind_sources import check_writable_bind_source


def _running_service_id(ws: Workspace, *, service: str) -> str | None:
    output = capture_compose(
        project=ws.project,
        args=["ps", "-q", "--status", "running", service],
        timeout_in_seconds=SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    return output.strip() or None


def _require_service_id(ws: Workspace, *, service: str, description: str) -> str:
    """Returns the ID of the running container of `service`.

    Raises CommandError that names the container as `description` when no
    such container runs.
    """
    container_id = _running_service_id(ws, service=service)
    if container_id is None:
        raise CommandError(f"{description} does not run")
    return container_id


def _require_network_holder_id(ws: Workspace) -> str:
    return _require_service_id(ws, service=NETWORK_HOLDER_SERVICE, description="the network holder")


def _require_app_gateway_proxy_id(ws: Workspace) -> str:
    return _require_service_id(
        ws, service=APP_GATEWAY_PROXY_SERVICE, description="the proxy of the app gateway"
    )


def _inspect_ip_address(container_id: str) -> ipaddress.IPv4Address:
    """Returns the address of the container `container_id` in the network of the project."""
    networks_json = capture_checked(
        [
            "docker",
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


def start(ws: Workspace, *, plan: ProjectPlan, egress_image_id: str) -> None:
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
    run_compose(project=ws.project, args=[*up_arguments, *services_before_box])
    network_holder_id = _require_network_holder_id(ws)
    app_gateway_proxy_rules.load(
        container=_require_app_gateway_proxy_id(ws),
        image=egress_image_id,
        app_port_translation=DestinationPortTranslation(
            # The box listens in the network namespace of the network holder.
            address=_inspect_ip_address(network_holder_id),
            requested_port=APP_URL_PORT,
            target_port=APP_PORT,
        ),
        timeout_in_seconds=SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    allowed_addresses = []
    if has_credential_proxy:
        credential_proxy_id = _require_service_id(
            ws, service=CREDENTIAL_PROXY_SERVICE, description="the credential proxy"
        )
        allowed_addresses.append(_inspect_ip_address(credential_proxy_id))
    box_egress.restrict(
        container=network_holder_id,
        image=egress_image_id,
        allowed_addresses=allowed_addresses,
        timeout_in_seconds=SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    run_compose(project=ws.project, args=up_arguments)


def is_box_running(ws: Workspace) -> bool:
    return _running_service_id(ws, service=BOX_SERVICE) is not None


def require_box_id(ws: Workspace) -> str:
    """Returns the ID of the running box of `ws`.

    Raises CommandError when the box does not run.
    """
    return _require_service_id(ws, service=BOX_SERVICE, description="the box")


def inspect_app_gateway_proxy_ip_address(ws: Workspace) -> ipaddress.IPv4Address:
    """Returns the address of the running proxy of the app gateway of `ws`.

    The address is in the network of the project. Raises CommandError when
    the proxy does not run, or when Docker does not give 1 address.
    """
    return _inspect_ip_address(_require_app_gateway_proxy_id(ws))


def read_box_log(ws: Workspace) -> str:
    """Returns what the box of `ws` has printed."""
    return capture_compose(
        project=ws.project,
        args=["logs", "--no-color", BOX_SERVICE],
        timeout_in_seconds=SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )


def run_in_box(ws: Workspace, command: Sequence[str], *, timeout_in_seconds: float) -> None:
    """Runs `command` in the running box of `ws`, and does not show its output.

    Raises CommandError when the command fails or does not end in
    `timeout_in_seconds`.
    """
    capture_compose(
        project=ws.project,
        args=["exec", "-T", BOX_SERVICE, *command],
        timeout_in_seconds=timeout_in_seconds,
    )


def has_containers(ws: Workspace) -> bool:
    """Returns whether the project of `ws` has a container, including a stopped one."""
    containers = capture_compose(
        project=ws.project,
        args=["ps", "-a", "-q"],
        timeout_in_seconds=SHORT_COMMAND_TIMEOUT_IN_SECONDS,
    )
    return bool(containers.strip())


def remove(ws: Workspace, *, timeout_in_seconds: float) -> None:
    """Removes the containers and the networks of the project of `ws`.

    Succeeds when the project has none.
    """
    # Compose warns when `down` finds nothing to remove (Docker Compose
    # v5.8.1). A cleanup after a failed start can find nothing, and the
    # warning there misleads the user who looks for the cause of the failure.
    try:
        has_containers_or_networks = compose_project_has_containers_or_networks(
            project=ws.project, timeout_in_seconds=SHORT_COMMAND_TIMEOUT_IN_SECONDS
        )
    except CommandError:
        # The check exists only to prevent the warning, so `down` runs also
        # when the check fails. `down` then reports the failure of Docker.
        has_containers_or_networks = True
    if has_containers_or_networks:
        run_compose(
            project=ws.project,
            args=["down", "--remove-orphans"],
            timeout_in_seconds=timeout_in_seconds,
        )
