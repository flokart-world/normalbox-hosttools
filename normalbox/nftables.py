"""Formats the text of a ruleset of nftables."""

from collections.abc import Iterable, Sequence

_TABLE = "normalbox"
_CHAIN = "egress"


def format_set(items: Iterable[object]) -> str:
    return "{ " + ", ".join(str(item) for item in items) + " }"


def format_table(
    *, family: str, hook: str, devices: Sequence[str] = (), rules: Sequence[str]
) -> str:
    """Returns a table with 1 chain of `rules` in `hook`.

    A hook of the family netdev needs `devices`, and the chain then applies
    to these network devices.
    """
    quoted_devices = format_set(f'"{device}"' for device in devices)
    device_clause = f" devices = {quoted_devices}" if devices else ""
    lines = [
        f"table {family} {_TABLE} {{",
        f"  chain {_CHAIN} {{",
        f"    type filter hook {hook}{device_clause} priority filter; policy accept;",
        *(f"    {rule}" for rule in rules),
        "  }",
        "}",
    ]
    return "\n".join(lines) + "\n"
