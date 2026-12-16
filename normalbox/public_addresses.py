"""Defines the public addresses.

A program that the user does not trust may connect to a public address
without a grant. normalbox limits the connections to each other address.
"""

import ipaddress

IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

# Every address outside these networks is a public address. The sources are
# the registries of IANA:
# https://www.iana.org/assignments/iana-ipv4-special-registry/
# https://www.iana.org/assignments/iana-ipv6-special-registry/
# https://www.iana.org/assignments/ipv6-address-space/
NON_PUBLIC_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = tuple(
    ipaddress.ip_network(text)
    for text in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/3",
        # These networks are every IPv6 address outside 2000::/3. A network
        # cannot be stated as the complement of another one.
        "::/3",
        "4000::/2",
        "8000::/1",
        # These networks are parts of 2000::/3.
        "2001::/23",
        "2001:db8::/32",
        "2002::/16",
        "3fff::/20",
    )
)


def is_public_address(ip_address: IpAddress) -> bool:
    """Returns whether a connection to `ip_address` needs no grant."""
    return not any(ip_address in network for network in NON_PUBLIC_NETWORKS)
