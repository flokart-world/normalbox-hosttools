"""Gives access to a registered workspace.

The access covers the files of the workspace, its configuration and its state
on the host.
"""

from dataclasses import dataclass
from pathlib import Path

from . import APP_DIR_NAME, tokens
from .config import CONFIG_FILE_NAME, MAX_CONFIG_BYTES, Config, parse_config
from .errors import CommandError
from .files import differs_from_real_path, open_directory, read_regular_file
from .ports import reserve_port
from .trust import WorkspaceGrant
from .xdg import runtime_home, state_home

NORMALBOX_DIR_NAME = ".normalbox"


def _state_base() -> Path:
    """Returns the directory that holds 1 state directory for each workspace."""
    return state_home() / APP_DIR_NAME


def _reject_links(path: Path) -> Path:
    # Workspace requires a real root, and the names below it are plain file
    # names, so any difference comes from a link.
    if differs_from_real_path(path):
        raise CommandError(f"{path} must not be or contain a symbolic link")
    return path


@dataclass(frozen=True)
class Workspace:
    """A registered workspace on the host.

    `grant.path` must be a real path. `Trust.find_grant` returns a grant with such a path.
    """

    grant: WorkspaceGrant

    def __post_init__(self) -> None:
        if differs_from_real_path(self.grant.path):
            raise ValueError(f"{self.grant.path} is not a real path")

    @property
    def root(self) -> Path:
        """Returns the directory of the workspace on the host."""
        return self.grant.path

    @property
    def name(self) -> str:
        """Returns the name under which `trust.yaml` registers the workspace."""
        return self.grant.name

    @property
    def container_root(self) -> str:
        """Returns the path of the workspace inside the container."""
        return f"/workspaces/{self.name}"

    @property
    def project(self) -> str:
        """Returns the name of the Compose project."""
        return f"normalbox-{self.name}"

    @property
    def state_dir(self) -> Path:
        """Returns the directory that keeps the state across runs."""
        return _state_base() / self.name

    @property
    def runtime_dir(self) -> Path:
        """Returns the directory that keeps the files of the current run."""
        base = runtime_home()
        if base is None:
            return self.state_dir / "run"
        return base / APP_DIR_NAME / self.name

    @property
    def token_path(self) -> Path:
        """Returns the path of the connection token of the editor."""
        return tokens.token_path(self.runtime_dir)

    def normalbox_dir(self) -> Path:
        """Returns the path of `.normalbox/` of the workspace.

        Raises CommandError when the path contains a symbolic link at the
        time of the call.
        """
        return _reject_links(self.root / NORMALBOX_DIR_NAME)

    def normalbox_file(self, name: str) -> Path:
        """Returns the path of `name` in `.normalbox/` of the workspace.

        `name` must be a plain file name, without '/'.

        Raises CommandError when the path contains a symbolic link at the
        time of the call.
        """
        if name in ("", ".", "..") or "/" in name:
            raise ValueError(f"{name!r} is not a plain file name")
        return _reject_links(self.root / NORMALBOX_DIR_NAME / name)

    def load_config(self) -> Config:
        """Returns the configuration of the workspace.

        Raises CommandError in the following cases:
        - `.normalbox` cannot be opened, is a symbolic link or is not a
          directory.
        - The configuration cannot be opened, is a symbolic link or is not a
          regular file.
        - The configuration is larger than MAX_CONFIG_BYTES bytes or is not
          valid.
        """
        # Both opens refuse a link, and the file is opened in the directory
        # that the first open found, so a link made between the opens is
        # not followed.
        normalbox_dir = self.root / NORMALBOX_DIR_NAME
        with open_directory(normalbox_dir) as dir_fd:
            try:
                config_file = read_regular_file(
                    Path(CONFIG_FILE_NAME),
                    limit=MAX_CONFIG_BYTES,
                    follow_links=False,
                    dir_fd=dir_fd,
                )
            except CommandError as read_error:
                # The error names the path relative to the directory.
                raise CommandError(f"{normalbox_dir}: {read_error}") from None
        return parse_config(config_file.data)

    def issue_token(self) -> str:
        """Returns a new connection token, which replaces the old one on disk."""
        return tokens.issue_token(self.runtime_dir)

    def remove_token(self) -> None:
        """Removes the connection token of the workspace, if it exists."""
        tokens.remove_token(self.runtime_dir)

    def reserve_port(self) -> int:
        """Returns the host port of the editor, and reserves it on first use."""
        return reserve_port(_state_base(), self.name)
