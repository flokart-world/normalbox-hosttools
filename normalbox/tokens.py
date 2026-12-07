"""Generates the tokens of a run, and keeps the connection token of the app."""

import secrets
from pathlib import Path

from .files import PRIVATE_FILE_MODE, make_private_directory, write_atomically

TOKEN_FILE_NAME = "token"
TOKEN_BYTE_COUNT = 32


def token_path(runtime_dir: Path) -> Path:
    """Returns the path of the token in `runtime_dir`."""
    return runtime_dir / TOKEN_FILE_NAME


def generate_token() -> str:
    """Returns a new random token in lowercase hexadecimal."""
    return secrets.token_hex(TOKEN_BYTE_COUNT)


def issue_token(runtime_dir: Path) -> str:
    """Writes a new token in `runtime_dir` over the old one and returns it."""
    make_private_directory(runtime_dir)
    token = generate_token()
    write_atomically(token, path=token_path(runtime_dir), mode=PRIVATE_FILE_MODE)
    return token


def remove_token(runtime_dir: Path) -> None:
    """Removes the token in `runtime_dir`, if it exists."""
    token_path(runtime_dir).unlink(missing_ok=True)
