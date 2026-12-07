"""Locates the base directories of the XDG Base Directory Specification."""

import os
from pathlib import Path


def _absolute_path_from_env(variable: str) -> Path | None:
    # The specification makes a relative path in the variable invalid, so
    # such a value is ignored.
    value = os.environ.get(variable)
    if value and os.path.isabs(value):
        return Path(value)
    return None


def config_home() -> Path:
    """Returns the base directory of the configuration files of the Unix user of the host."""
    return _absolute_path_from_env("XDG_CONFIG_HOME") or Path.home() / ".config"


def data_home() -> Path:
    """Returns the base directory of the data files of the Unix user of the host."""
    return _absolute_path_from_env("XDG_DATA_HOME") or Path.home() / ".local" / "share"


def state_home() -> Path:
    """Returns the base directory of the state files of the Unix user of the host."""
    return _absolute_path_from_env("XDG_STATE_HOME") or Path.home() / ".local" / "state"


def runtime_home() -> Path | None:
    """Returns the base directory of the runtime files of the Unix user of the host.

    Returns None when the variable does not hold an absolute path, because
    the specification defines no default for this directory.
    """
    return _absolute_path_from_env("XDG_RUNTIME_DIR")
