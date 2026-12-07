"""Gives access to a registered workspace.

The access covers the files of the workspace, its configuration and its state
on the host.
"""

from dataclasses import dataclass
from pathlib import Path

from . import tokens
from .errors import CommandError
from .files import (
    CopyQuota,
    copy_directory,
    differs_from_real_path,
    open_directory,
    read_regular_file,
)
from .guest_config import (
    GUEST_CONFIG_FILE_NAME,
    MAX_GUEST_CONFIG_BYTES,
    GuestConfig,
    parse_guest_config,
)
from .hosttools_dirs import hosttools_runtime_dir, hosttools_state_dir, make_hosttools_state_dir
from .ports import reserve_port
from .trust import WorkspaceGrant

NORMALBOX_DIR_NAME = ".normalbox"
# The copy is written in the runtime directory, which is often a small
# tmpfs that the session of the user shares. The definition of an image
# needs little more than a few scripts and configuration files.
NORMALBOX_COPY_QUOTA = CopyQuota(max_bytes=64 * 1024 * 1024, max_entries=10_000, max_depth=16)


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
        return hosttools_state_dir() / self.name

    @property
    def runtime_dir(self) -> Path:
        """Returns the directory that keeps the files of the current run."""
        base = hosttools_runtime_dir()
        if base is None:
            return self.state_dir / "run"
        return base / self.name

    @property
    def token_path(self) -> Path:
        """Returns the path of the connection token of the app."""
        return tokens.token_path(self.runtime_dir)

    def copy_normalbox_dir(self, target: Path) -> None:
        """Copies the content of `.normalbox/` of the workspace into the empty directory `target`.

        The copy follows no symbolic link, and is limited by NORMALBOX_COPY_QUOTA.

        Raises CommandError in the following cases:
        - `.normalbox` cannot be opened, is a symbolic link or is not a
          directory.
        - An entry cannot be read, or is not a regular file or a directory.
        - The tree is larger than NORMALBOX_COPY_QUOTA.
        - The copy cannot be written.
        """
        normalbox_dir = self.root / NORMALBOX_DIR_NAME
        with open_directory(normalbox_dir) as dir_fd:
            copy_directory(
                dir_fd, source_path=normalbox_dir, target_dir=target, quota=NORMALBOX_COPY_QUOTA
            )

    def load_guest_config(self) -> GuestConfig:
        """Returns the configuration of the workspace.

        Raises CommandError in the following cases:
        - `.normalbox` cannot be opened, is a symbolic link or is not a
          directory.
        - The configuration cannot be opened, is a symbolic link or is not a
          regular file.
        - The configuration is larger than MAX_GUEST_CONFIG_BYTES bytes or is not
          valid.
        """
        # Both opens refuse a link, and the file is opened in the directory
        # that the first open found, so a link made between the opens is
        # not followed.
        normalbox_dir = self.root / NORMALBOX_DIR_NAME
        with open_directory(normalbox_dir) as dir_fd:
            try:
                config_file = read_regular_file(
                    Path(GUEST_CONFIG_FILE_NAME),
                    limit=MAX_GUEST_CONFIG_BYTES,
                    follow_links=False,
                    dir_fd=dir_fd,
                )
            except CommandError as read_error:
                # The error names the path relative to the directory.
                raise CommandError(f"{normalbox_dir}: {read_error}") from None
        return parse_guest_config(config_file.data)

    def issue_token(self) -> str:
        """Returns a new connection token, which replaces the old one on disk."""
        return tokens.issue_token(self.runtime_dir)

    def remove_token(self) -> None:
        """Removes the connection token of the workspace, if it exists."""
        tokens.remove_token(self.runtime_dir)

    def reserve_port(self) -> int:
        """Returns the host port of the app, and reserves it on first use."""
        return reserve_port(hosttools_state_dir=make_hosttools_state_dir(), name=self.name)
