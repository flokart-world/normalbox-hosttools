"""Host tools of normalbox."""

import tomllib
from pathlib import Path

HOSTTOOLS_DIR_NAME = "normalbox"
HOSTTOOLS_ROOT = Path(__file__).resolve().parent.parent


def read_version() -> str:
    """Returns the version of the host tools that pyproject.toml of this repository defines."""
    with open(HOSTTOOLS_ROOT / "pyproject.toml", "rb") as file:
        return tomllib.load(file)["project"]["version"]
