import tomllib
from pathlib import Path

HOSTTOOLS_DIR_NAME = "normalbox"
HOSTTOOLS_ROOT = Path(__file__).resolve().parent.parent


def read_version() -> str:
    with open(HOSTTOOLS_ROOT / "pyproject.toml", "rb") as file:
        return tomllib.load(file)["project"]["version"]
