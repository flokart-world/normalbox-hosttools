"""Reads and changes the network namespace of a container.

The rules of nftables of a namespace limit the programs in it. A program can
change the rules only with the capability NET_ADMIN in that namespace. So
each program in the namespace that the user does not trust must run without
that capability.
"""

import ipaddress
from collections.abc import Sequence
from dataclasses import dataclass

from .docker_client import DockerClient
from .errors import CommandError
from .joined_containers import build_joined_container_options
from .public_addresses import IpAddress
from .shared_images import NOBODY_USER
from .terminal_text import quote_untrusted_text

LOOPBACK_DEVICE = "lo"

_RESOLV_CONF = "/etc/resolv.conf"
_ROOT_USER = "0:0"
_NET_DEVICES_DIR = "/sys/class/net"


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


def _build_run_arguments(
    *, container: str, image: str, options: Sequence[str], command: Sequence[str]
) -> list[str]:
    return [
        "run",
        "--rm",
        *build_joined_container_options(container),
        *options,
        image,
        *command,
    ]


@dataclass(frozen=True, kw_only=True)
class NetworkNamespace:
    """The network namespace of `container`.

    `container` is the ID or the name of a running container. Each method
    runs a command of `image` in a container that joins the namespace, so
    `image` must have nft, cat and ls in its path. `docker_client` runs the
    container. Each method raises CommandError when its command fails.
    """

    container: str
    image: str
    docker_client: DockerClient
    timeout_in_seconds: float

    def _run(
        self, command: Sequence[str], *, options: Sequence[str], input_text: str | None = None
    ) -> str:
        return self.docker_client.capture(
            _build_run_arguments(
                container=self.container,
                image=self.image,
                options=options,
                command=command,
            ),
            input_text=input_text,
            timeout_in_seconds=self.timeout_in_seconds,
        )

    def read_name_servers(self) -> tuple[IpAddress, ...]:
        """Returns the name servers of /etc/resolv.conf of the container."""
        # A container that joins the network namespace of another container
        # gets the resolv.conf file of that container
        # (initializeNetworkingPaths() in daemon/container_operations_unix.go
        # of Docker Engine 29.10.1).
        resolv_conf = self._run(["cat", _RESOLV_CONF], options=["--user", NOBODY_USER])
        return parse_name_servers(resolv_conf)

    def read_devices(self) -> list[str]:
        """Returns the names of the network devices of the namespace, without the loopback one."""
        names = self._run(["ls", _NET_DEVICES_DIR], options=["--user", NOBODY_USER]).split()
        return [name for name in names if name != LOOPBACK_DEVICE]

    def load(self, ruleset: str) -> None:
        """Loads `ruleset` of nftables into the namespace."""
        self._run(
            ["nft", "-f", "-"],
            options=["-i", "--cap-add", "NET_ADMIN", "--user", _ROOT_USER],
            input_text=ruleset,
        )
