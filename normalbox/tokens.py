"""Keeps the connection token of the editor of a workspace."""

import os
import secrets
from pathlib import Path

from .files import write_atomically

TOKEN_FILE_NAME = "token"
TOKEN_BYTE_COUNT = 32

_RUNTIME_DIR_MODE = 0o700
_TOKEN_FILE_MODE = 0o600


def token_path(runtime_dir: Path) -> Path:
    """Returns the path of the token in `runtime_dir`."""
    return runtime_dir / TOKEN_FILE_NAME


def issue_token(runtime_dir: Path) -> str:
    """Writes a new token in `runtime_dir` over the old one and returns it."""
    runtime_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(runtime_dir, _RUNTIME_DIR_MODE)
    token = secrets.token_hex(TOKEN_BYTE_COUNT)
    write_atomically(token_path(runtime_dir), token, mode=_TOKEN_FILE_MODE)
    return token


def remove_token(runtime_dir: Path) -> None:
    """Removes the token in `runtime_dir`, if it exists."""
    token_path(runtime_dir).unlink(missing_ok=True)
