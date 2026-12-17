"""Limits the destinations that the programs in the namespace of the box can send packets to.

The namespace is the network namespace of a container. The rules apply to
the packets that the IP stack sends, and a packet socket sends a frame
without the IP stack. So each program in the namespace that the user does
not trust must run without the capability NET_RAW.
"""

from collections.abc import Sequence

from . import destination_rules
from .docker_client import DockerClient
from .network_namespace import LOOPBACK_DEVICE, NetworkNamespace
from .nftables import format_filter_chain, format_table
from .public_addresses import IpAddress


def build_ruleset(
    *, allowed_addresses: Sequence[IpAddress], name_servers: Sequence[IpAddress]
) -> str:
    """Returns the rules of nftables for the network namespace of the box.

    The rules reject each packet that the IP stack of the namespace sends to
    an address that is not public. They accept a packet to each of
    `allowed_addresses`, a packet to port 53 of each of `name_servers`, a
    packet on the loopback interface, a packet of a connection that another
    host opened, and the neighbor discovery messages of IPv6.
    """
    rules = [
        # The loopback interface carries only the packets between the
        # programs of the namespace. The DNS server of Docker also listens
        # there, on 127.0.0.11.
        f'oifname "{LOOPBACK_DEVICE}" accept',
        # The app gateway connects to the app from a private address.
        destination_rules.ACCEPT_ESTABLISHED_RULE,
        *destination_rules.build_rules(
            allowed_addresses=allowed_addresses,
            name_servers=name_servers,
            verdict=destination_rules.REJECT_VERDICT,
        ),
    ]
    return format_table(
        family="inet", chains=[format_filter_chain(name="egress", hook="output", rules=rules)]
    )


def restrict(
    *,
    container: str,
    image: str,
    allowed_addresses: Sequence[IpAddress],
    docker_client: DockerClient,
    timeout_in_seconds: float,
) -> None:
    """Loads the rules of build_ruleset into the network namespace of `container`.

    The name servers of the rules are those of /etc/resolv.conf of the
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
        build_ruleset(
            allowed_addresses=allowed_addresses, name_servers=namespace.read_name_servers()
        )
    )
