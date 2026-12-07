"""Locates the directories of the host tools in the base directories of XDG."""

from pathlib import Path

from . import HOSTTOOLS_DIR_NAME
from .xdg import config_home, data_home, runtime_home, state_home


def hosttools_config_dir() -> Path:
    """Returns the directory that holds the configuration files of the host tools."""
    return config_home() / HOSTTOOLS_DIR_NAME


def hosttools_data_dir() -> Path:
    """Returns the directory that holds the data files of the host tools."""
    return data_home() / HOSTTOOLS_DIR_NAME


def hosttools_state_dir() -> Path:
    """Returns the directory that holds the state files of the host tools."""
    return state_home() / HOSTTOOLS_DIR_NAME


def make_hosttools_state_dir() -> Path:
    """Creates the directory of hosttools_state_dir, if needed, and returns it."""
    directory = hosttools_state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def hosttools_runtime_dir() -> Path | None:
    """Returns the runtime directory of the host tools, or None without a usable XDG_RUNTIME_DIR."""
    base = runtime_home()
    return None if base is None else base / HOSTTOOLS_DIR_NAME
