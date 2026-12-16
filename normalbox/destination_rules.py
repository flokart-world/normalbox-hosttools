"""Builds the rules of nftables that select a packet by its destination."""

from collections.abc import Sequence

from .nftables import format_set
from .public_addresses import NON_PUBLIC_NETWORKS, IpAddress

_DNS_PORT = 53
REJECT_VERDICT = "reject with icmpx admin-prohibited"
# A chain of the hook output needs this rule before the verdict, because the
# answers to a host at an address that is not public go to that address.
ACCEPT_ESTABLISHED_RULE = "ct state established accept"


def build_accept_rules(addresses: Sequence[IpAddress], *, port: int | None = None) -> list[str]:
    """Returns the rules that accept a packet to each of `addresses`.

    With `port`, the rules accept only a TCP or UDP packet to that port.
    """
    port_condition = "" if port is None else f" meta l4proto {{ tcp, udp }} th dport {port}"
    rules = []
    for version, family in ((4, "ip"), (6, "ip6")):
        selected = [address for address in addresses if address.version == version]
        if selected:
            rules.append(f"{family} daddr {format_set(selected)}{port_condition} accept")
    return rules


def build_rules(
    *, allowed_addresses: Sequence[IpAddress], name_servers: Sequence[IpAddress], verdict: str
) -> list[str]:
    """Returns the rules that give `verdict` to each packet to an address that is not public.

    The rules first accept a packet to each of `allowed_addresses`, and a
    packet to port 53 of each of `name_servers`.
    """
    non_public_ipv4 = [network for network in NON_PUBLIC_NETWORKS if network.version == 4]
    non_public_ipv6 = [network for network in NON_PUBLIC_NETWORKS if network.version == 6]
    return [
        *build_accept_rules(allowed_addresses),
        *build_accept_rules(name_servers, port=_DNS_PORT),
        # A host finds its neighbors and its routers on an IPv6 link with
        # these messages, whose destinations are link-local and multicast
        # addresses (RFC 4861).
        "icmpv6 type { nd-router-solicit, nd-neighbor-solicit, nd-neighbor-advert } accept",
        f"ip daddr {format_set(non_public_ipv4)} {verdict}",
        f"ip6 daddr {format_set(non_public_ipv6)} {verdict}",
    ]
