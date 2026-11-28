"""Defines the form of a name in the settings of normalbox."""

import re

# The form is a host name label of RFC 1123 in lowercase. A Docker object
# name such as `normalbox-<name>` (restrictedNamePattern of Moby) and a
# systemd unit name (systemd.unit(5)) accept such a label as a part, so the
# names that are built from it need no escaping.
NAME_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
NAME_RULE = "1 to 63 lowercase letters, digits and '-', and must not start or end with '-'"
