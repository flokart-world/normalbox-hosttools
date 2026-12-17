"""Limits the destinations that the programs in the namespace of the builder can send packets to.

The namespace is the network namespace of a container. The rules apply to
each frame that leaves through a network device, and they have no state of
the connections. So they also drop the answer of a program in the namespace
to a host at an address that is not public.
"""

from collections.abc import Sequence

from . import destination_rules
from .docker_client import DockerClient
from .network_namespace import NetworkNamespace
from .nftables import format_filter_chain, format_table
from .public_addresses import IpAddress


def build_ruleset(*, devices: Sequence[str], name_servers: Sequence[IpAddress]) -> str:
    """Returns the rules of nftables for the network namespace of the builder.

    The rules drop each frame that leaves the namespace through one of
    `devices` with a packet to an address that is not public. They accept a
    packet to port 53 of each of `name_servers`, and the neighbor discovery
    messages of IPv6.
    """
    rules = destination_rules.build_rules(
        allowed_addresses=(), name_servers=name_servers, verdict="drop"
    )
    return format_table(
        family="netdev",
        chains=[format_filter_chain(name="egress", hook="egress", devices=devices, rules=rules)],
    )


def restrict(
    *, container: str, image: str, docker_client: DockerClient, timeout_in_seconds: float
) -> None:
    """Loads the rules of build_ruleset into the network namespace of `container`.

    The rules cover each network device that NetworkNamespace.read_devices
    returns at the call, and the name servers of /etc/resolv.conf of the
    container. `container`, `image` and `docker_client` are those of
    NetworkNamespace. The caller must call this before the namespace gets a
    program that the user does not trust. Raises CommandError when the rules
    are not loaded.
    """
    namespace = NetworkNamespace(
        container=container,
        image=image,
        docker_client=docker_client,
        timeout_in_seconds=timeout_in_seconds,
    )
    namespace.load(
        build_ruleset(devices=namespace.read_devices(), name_servers=namespace.read_name_servers())
    )
