"""The rules of nftables in the network namespace of the proxy of the app gateway.

The rules have 2 parts. A chain limits the destinations of the proxy, as the
rules of box_egress limit the box. Another chain changes the destination port
of a packet for the app, and it restricts no destination.
"""

from collections.abc import Sequence

from ... import destination_rules
from ...docker_client import DockerClient
from ...network_namespace import LOOPBACK_DEVICE, NetworkNamespace
from ...nftables import (
    DestinationPortTranslation,
    format_destination_port_translation_chain,
    format_filter_chain,
    format_table,
)
from ...public_addresses import IpAddress


def build_ruleset(
    *, app_port_translation: DestinationPortTranslation, name_servers: Sequence[IpAddress]
) -> str:
    """Returns the rules for the network namespace of the proxy.

    The rules apply `app_port_translation`. They reject each packet that the IP
    stack of the namespace sends to an address that is not public. Before
    that, they accept the following packets:

    - a packet to the target port of `app_port_translation`
    - a packet to port 53 of each of `name_servers`
    - a packet on the loopback interface to one of `name_servers`
    - an ICMP or ICMPv6 packet on the loopback interface
    - a packet of an established connection
    - the neighbor discovery messages of IPv6
    """
    loopback_name_server_rules = destination_rules.build_accept_rules(name_servers)
    filter_rules = [
        # The DNS server of Docker listens on the loopback interface, on
        # 127.0.0.11. The rule names no port, because rules of Docker in the
        # namespace send a packet for port 53 of that address to another
        # port. `nft list ruleset` showed these rules in a container of
        # Docker Engine 29.10.1. The rules do not accept every packet on the
        # loopback interface, because the proxy also listens there.
        *(f'oifname "{LOOPBACK_DEVICE}" {rule}' for rule in loopback_name_server_rules),
        # A rule that rejects a packet makes the kernel send an ICMP message
        # to the program that sent the packet. That message passes this
        # chain on the loopback interface. In a test with Linux 6.18, Squid
        # 7.6 without this rule waited 60 seconds for each rejected
        # destination.
        f'oifname "{LOOPBACK_DEVICE}" meta l4proto {{ icmp, icmpv6 }} accept',
        # A program on the host connects to the proxy from a private address.
        destination_rules.ACCEPT_ESTABLISHED_RULE,
        (
            f"ip daddr {app_port_translation.address}"
            f" tcp dport {app_port_translation.target_port} accept"
        ),
        *destination_rules.build_rules(
            allowed_addresses=(),
            name_servers=name_servers,
            verdict=destination_rules.REJECT_VERDICT,
        ),
    ]
    return format_table(
        family="inet",
        chains=[
            format_destination_port_translation_chain(
                name="app_port_translation", translation=app_port_translation
            ),
            format_filter_chain(name="egress", hook="output", rules=filter_rules),
        ],
    )


def load(
    *,
    container: str,
    image: str,
    app_port_translation: DestinationPortTranslation,
    docker_client: DockerClient,
    timeout_in_seconds: float,
) -> None:
    """Loads the rules of build_ruleset into the network namespace of `container`.

    The name servers of the rules are those of /etc/resolv.conf of the
    container. `container`, `image` and `docker_client` are those of
    NetworkNamespace. The caller must call this before the proxy in
    `container` receives a request. Raises CommandError when the rules are
    not loaded.
    """
    namespace = NetworkNamespace(
        container=container,
        image=image,
        docker_client=docker_client,
        timeout_in_seconds=timeout_in_seconds,
    )
    namespace.load(
        build_ruleset(
            app_port_translation=app_port_translation, name_servers=namespace.read_name_servers()
        )
    )
