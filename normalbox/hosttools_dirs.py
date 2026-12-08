from pathlib import Path

from . import HOSTTOOLS_DIR_NAME
from .xdg import config_home, data_home, runtime_home, state_home


def hosttools_config_dir() -> Path:
    return config_home() / HOSTTOOLS_DIR_NAME


def hosttools_data_dir() -> Path:
    return data_home() / HOSTTOOLS_DIR_NAME


def hosttools_state_dir() -> Path:
    return state_home() / HOSTTOOLS_DIR_NAME


def make_hosttools_state_dir() -> Path:
    directory = hosttools_state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def hosttools_runtime_dir() -> Path | None:
    base = runtime_home()
    return None if base is None else base / HOSTTOOLS_DIR_NAME
