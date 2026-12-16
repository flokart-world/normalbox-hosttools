"""Formats the text of a ruleset of nftables."""

import ipaddress
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

_TABLE = "normalbox"


@dataclass(frozen=True, kw_only=True)
class DestinationPortTranslation:
    """The change of the destination TCP port of a packet for `address`.

    The port changes from `requested_port` to `target_port`, and the address
    stays the same.
    """

    address: ipaddress.IPv4Address
    requested_port: int
    target_port: int


def format_set(items: Iterable[object]) -> str:
    return "{ " + ", ".join(str(item) for item in items) + " }"


def _format_chain(*, name: str, declaration: str, rules: Sequence[str]) -> str:
    lines = [
        f"  chain {name} {{",
        f"    {declaration}; policy accept;",
        *(f"    {rule}" for rule in rules),
        "  }",
    ]
    return "\n".join(lines) + "\n"


def format_filter_chain(
    *, name: str, hook: str, devices: Sequence[str] = (), rules: Sequence[str]
) -> str:
    """Returns the chain `name` of `rules` in `hook`.

    A hook of the family netdev needs `devices`, and the chain then applies
    to these network devices.
    """
    quoted_devices = format_set(f'"{device}"' for device in devices)
    device_clause = f" devices = {quoted_devices}" if devices else ""
    return _format_chain(
        name=name,
        declaration=f"type filter hook {hook}{device_clause} priority filter",
        rules=rules,
    )


def format_destination_port_translation_chain(
    *, name: str, translation: DestinationPortTranslation
) -> str:
    """Returns the chain `name` that applies `translation`.

    The chain applies to the packets that the IP stack of the network
    namespace sends.
    """
    address = translation.address
    return _format_chain(
        name=name,
        declaration="type nat hook output priority dstnat",
        rules=[
            f"ip daddr {address} tcp dport {translation.requested_port}"
            f" dnat ip to {address}:{translation.target_port}"
        ],
    )


def format_table(*, family: str, chains: Sequence[str]) -> str:
    """Returns the table of `chains`, each of which is the text of a chain."""
    return f"table {family} {_TABLE} {{\n" + "".join(chains) + "}\n"
