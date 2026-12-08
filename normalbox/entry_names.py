"""Defines the form of the name of an entry in the settings, such as a workspace or an upstream."""

import re

from .errors import CommandError

# The form is a host name label of RFC 1123 in lowercase, so that a name can
# be used as a host name with no change. A Docker object name such as
# `normalbox-<name>` (restrictedNamePattern of Moby) and a systemd unit name
# (systemd.unit(5)) also accept such a label as a part, so the names that
# are built from it need no escaping.
ENTRY_NAME_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
ENTRY_NAME_RULE = "1 to 63 lowercase letters, digits and '-', and must not start or end with '-'"


def check_entry_name(name: object, *, context: str) -> str:
    """Returns `name`, or raises CommandError unless it is a string of the form of ENTRY_NAME_RE.

    The error says that `context` has the name.
    """
    if not isinstance(name, str) or not ENTRY_NAME_RE.fullmatch(name):
        raise CommandError(f"{context} has the name {name!r}. A name must have {ENTRY_NAME_RULE}.")
    return name
