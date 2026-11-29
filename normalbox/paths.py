"""Locates the directory that the host tools keep their state in."""

from pathlib import Path

from . import APP_DIR_NAME
from .xdg import state_home


def app_state_home() -> Path:
    """Returns the directory that holds the state files of the host tools."""
    return state_home() / APP_DIR_NAME


def make_app_state_home() -> Path:
    """Creates the directory of app_state_home, if needed, and returns it."""
    directory = app_state_home()
    directory.mkdir(parents=True, exist_ok=True)
    return directory
