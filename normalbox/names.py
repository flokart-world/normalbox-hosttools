"""Defines the form of a name in the settings of normalbox."""

import re

from .errors import CommandError

# The form is a host name label of RFC 1123 in lowercase. A Docker object
# name such as `normalbox-<name>` (restrictedNamePattern of Moby) and a
# systemd unit name (systemd.unit(5)) accept such a label as a part, so the
# names that are built from it need no escaping.
NAME_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
NAME_RULE = "1 to 63 lowercase letters, digits and '-', and must not start or end with '-'"


def check_name(context: str, name: object) -> str:
    """Returns `name`, or raises CommandError unless it is a string of the form of NAME_RE.

    The error says that `context` has the name.
    """
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise CommandError(f"{context} has the name {name!r}. A name must have {NAME_RULE}.")
    return name
