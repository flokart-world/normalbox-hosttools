"""A host name that the tools write into configuration files."""

import re
from dataclasses import dataclass

# A label of a host name has at most 63 characters (RFC 1035).
_HOST_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
_HOST_NAME_RE = re.compile(rf"{_HOST_LABEL}(\.{_HOST_LABEL})*")


@dataclass(frozen=True)
class HostName:
    """A host name of labels of lowercase letters, digits and `-`, joined by `.`."""

    text: str

    def __post_init__(self) -> None:
        if not _HOST_NAME_RE.fullmatch(self.text):
            raise ValueError(f"invalid host name: {self.text!r}")

    def __str__(self) -> str:
        return self.text
