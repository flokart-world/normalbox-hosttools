"""Limits the destinations that the programs in a network namespace can send packets to.

The limits are rules of nftables in the network namespace of a container. A
program can change the rules only with the capability NET_ADMIN in that
namespace. So each program in the namespace that the user does not trust
must run without that capability.

Each of the 2 sets of rules limits a namespace only under a condition:

- The rules of the box apply to the packets that the IP stack sends, and a
  packet socket sends a frame without the IP stack. So each program in the
  namespace that the user does not trust must run without the capability
  NET_RAW.
- The rules of the builder apply to each frame that leaves through a network
  device, and they have no state of the connections. So they also drop the
  answer of a program in the namespace to a host at an address that is not
  public.
"""

import ipaddress
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .commands import capture_checked
from .errors import CommandError
from .joined_containers import build_joined_container_options
from .public_addresses import NON_PUBLIC_NETWORKS
from .shared_images import NOBODY_USER
from .terminal_text import quote_untrusted_text

IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

_TABLE = "normalbox"
_RESOLV_CONF = "/etc/resolv.conf"
_DNS_PORT = 53
_ROOT_USER = "0:0"
_NET_DEVICES_DIR = "/sys/class/net"
_LOOPBACK_DEVICE = "lo"


def parse_name_servers(resolv_conf: str) -> tuple[IpAddress, ...]:
    """Returns the addresses of the `nameserver` lines of the text of a resolv.conf file.

    Raises CommandError for a line whose value is not an IP address.
    """
    name_servers = []
    for line in resolv_conf.splitlines():
        words = line.split()
        if len(words) < 2 or words[0] != "nameserver":
            continue
        # A link-local IPv6 address can end with the name of an interface,
        # as in fe80::1%eth0 (RFC 4007, section 11). The destination address
        # of a packet does not carry the name, so the rule gets the address
        # without the name.
        address_text = words[1].partition("%")[0]
        try:
            name_servers.append(ipaddress.ip_address(address_text))
        except ValueError:
            raise CommandError(
                f"{_RESOLV_CONF} of the container has a name server that is not an IP address:"
                f" {quote_untrusted_text(words[1])}"
            ) from None
    return tuple(name_servers)


def _format_set(items: Iterable[object]) -> str:
    return "{ " + ", ".join(str(item) for item in items) + " }"


def _build_accept_rules(addresses: Sequence[IpAddress], *, port: int | None = None) -> list[str]:
    """Returns the rules that accept a packet to each of `addresses`.

    With `port`, the rules accept only a TCP or UDP packet to that port.
    """
    port_condition = "" if port is None else f" meta l4proto {{ tcp, udp }} th dport {port}"
    rules = []
    for version, family in ((4, "ip"), (6, "ip6")):
        selected = [address for address in addresses if address.version == version]
        if selected:
            rules.append(f"{family} daddr {_format_set(selected)}{port_condition} accept")
    return rules


def _build_destination_rules(
    *, allowed_addresses: Sequence[IpAddress], name_servers: Sequence[IpAddress], verdict: str
) -> list[str]:
    """Returns the rules that give `verdict` to each packet to an address that is not public.

    The rules first accept a packet to each of `allowed_addresses`, and a
    packet to port 53 of each of `name_servers`.
    """
    non_public_ipv4 = [network for network in NON_PUBLIC_NETWORKS if network.version == 4]
    non_public_ipv6 = [network for network in NON_PUBLIC_NETWORKS if network.version == 6]
    return [
        *_build_accept_rules(allowed_addresses),
        *_build_accept_rules(name_servers, port=_DNS_PORT),
        # A host finds its neighbors and its routers on an IPv6 link with
        # these messages, whose destinations are link-local and multicast
        # addresses (RFC 4861).
        "icmpv6 type { nd-router-solicit, nd-neighbor-solicit, nd-neighbor-advert } accept",
        f"ip daddr {_format_set(non_public_ipv4)} {verdict}",
        f"ip6 daddr {_format_set(non_public_ipv6)} {verdict}",
    ]


def _format_table(
    *, family: str, hook: str, devices: Sequence[str] = (), rules: Sequence[str]
) -> str:
    """Returns a table with 1 chain of `rules` in `hook`.

    A hook of the family netdev needs `devices`, and the chain then applies
    to these network devices.
    """
    quoted_devices = _format_set(f'"{device}"' for device in devices)
    device_clause = f" devices = {quoted_devices}" if devices else ""
    lines = [
        f"table {family} {_TABLE} {{",
        "  chain egress {",
        f"    type filter hook {hook}{device_clause} priority filter; policy accept;",
        *(f"    {rule}" for rule in rules),
        "  }",
        "}",
    ]
    return "\n".join(lines) + "\n"


def build_box_ruleset(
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
        f'oifname "{_LOOPBACK_DEVICE}" accept',
        # The app gateway connects to the app, and the answers go to a
        # private address.
        "ct state established accept",
        *_build_destination_rules(
            allowed_addresses=allowed_addresses,
            name_servers=name_servers,
            verdict="reject with icmpx admin-prohibited",
        ),
    ]
    return _format_table(family="inet", hook="output", rules=rules)


def build_builder_ruleset(*, devices: Sequence[str], name_servers: Sequence[IpAddress]) -> str:
    """Returns the rules of nftables for the network namespace of the builder.

    The rules drop each frame that leaves the namespace through one of
    `devices` with a packet to an address that is not public. They accept a
    packet to port 53 of each of `name_servers`, and the neighbor discovery
    messages of IPv6.
    """
    return _format_table(
        family="netdev",
        hook="egress",
        devices=devices,
        rules=_build_destination_rules(
            allowed_addresses=(), name_servers=name_servers, verdict="drop"
        ),
    )


def _build_run_command(
    *, container: str, image: str, options: Sequence[str], command: Sequence[str]
) -> list[str]:
    return [
        "docker",
        "run",
        "--rm",
        *build_joined_container_options(container),
        *options,
        image,
        *command,
    ]


@dataclass(frozen=True, kw_only=True)
class _NamespaceRunner:
    """Runs the commands that read and change the network namespace of `container`."""

    container: str
    image: str
    timeout_in_seconds: float

    def _run(
        self, command: Sequence[str], *, options: Sequence[str], input_text: str | None = None
    ) -> str:
        return capture_checked(
            _build_run_command(
                container=self.container,
                image=self.image,
                options=options,
                command=command,
            ),
            input_text=input_text,
            timeout_in_seconds=self.timeout_in_seconds,
        )

    def read_name_servers(self) -> tuple[IpAddress, ...]:
        # A container that joins the network namespace of another container
        # gets the resolv.conf file of that container
        # (initializeNetworkingPaths() in daemon/container_operations_unix.go
        # of Docker Engine 29.10.1).
        resolv_conf = self._run(["cat", _RESOLV_CONF], options=["--user", NOBODY_USER])
        return parse_name_servers(resolv_conf)

    def read_devices(self) -> list[str]:
        """Returns the names of the network devices of the namespace, without the loopback one."""
        names = self._run(["ls", _NET_DEVICES_DIR], options=["--user", NOBODY_USER]).split()
        return [name for name in names if name != _LOOPBACK_DEVICE]

    def load(self, ruleset: str) -> None:
        self._run(
            ["nft", "-f", "-"],
            options=["-i", "--cap-add", "NET_ADMIN", "--user", _ROOT_USER],
            input_text=ruleset,
        )


def restrict_box_egress(
    *,
    container: str,
    image: str,
    allowed_addresses: Sequence[IpAddress],
    timeout_in_seconds: float,
) -> None:
    """Loads the rules of build_box_ruleset into the network namespace of `container`.

    `container` is the ID or the name of a running container. The name
    servers of the rules are those of /etc/resolv.conf of the container.
    `image` must have nft, cat and ls in its path. The caller must call this
    before the namespace gets a program that the user does not trust.
    Raises CommandError when the rules are not loaded.
    """
    runner = _NamespaceRunner(
        container=container, image=image, timeout_in_seconds=timeout_in_seconds
    )
    runner.load(
        build_box_ruleset(
            allowed_addresses=allowed_addresses, name_servers=runner.read_name_servers()
        )
    )


def restrict_builder_egress(*, container: str, image: str, timeout_in_seconds: float) -> None:
    """Loads the rules of build_builder_ruleset into the network namespace of `container`.

    The rules cover each network device that the namespace has at the call,
    and the name servers of /etc/resolv.conf of the container. The other
    conditions are those of restrict_box_egress.
    """
    runner = _NamespaceRunner(
        container=container, image=image, timeout_in_seconds=timeout_in_seconds
    )
    runner.load(
        build_builder_ruleset(
            devices=runner.read_devices(), name_servers=runner.read_name_servers()
        )
    )
