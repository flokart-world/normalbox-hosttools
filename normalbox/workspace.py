"""Gives access to a registered workspace.

The access covers the files of the workspace, its configuration and its state
on the host.
"""

from dataclasses import dataclass
from pathlib import Path

from . import APP_DIR_NAME, tokens
from .config import CONFIG_FILE_NAME, MAX_CONFIG_BYTES, Config, parse_config
from .errors import CommandError
from .feature_names import check_feature_names
from .features.base import FeatureRegistry
from .files import (
    CopyLimits,
    copy_directory,
    differs_from_real_path,
    open_directory,
    read_regular_file,
)
from .paths import app_state_home, make_app_state_home
from .ports import reserve_port
from .trust import WorkspaceGrant
from .xdg import runtime_home

NORMALBOX_DIR_NAME = ".normalbox"
# The copy is written in the runtime directory, which is often a small
# tmpfs that the session of the user shares. The definition of an image
# needs little more than a few scripts and configuration files.
NORMALBOX_COPY_LIMITS = CopyLimits(max_bytes=64 * 1024 * 1024, max_entries=10_000, max_depth=16)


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
        return app_state_home() / self.name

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

    def copy_normalbox_dir(self, target: Path) -> None:
        """Copies the content of `.normalbox/` of the workspace into the empty directory `target`.

        The copy follows no symbolic link, and is limited by NORMALBOX_COPY_LIMITS.

        Raises CommandError in the following cases:
        - `.normalbox` cannot be opened, is a symbolic link or is not a
          directory.
        - An entry cannot be read, or is not a regular file or a directory.
        - The tree is larger than NORMALBOX_COPY_LIMITS.
        - The copy cannot be written.
        """
        normalbox_dir = self.root / NORMALBOX_DIR_NAME
        with open_directory(normalbox_dir) as dir_fd:
            copy_directory(
                dir_fd, source_path=normalbox_dir, target_dir=target, limits=NORMALBOX_COPY_LIMITS
            )

    def load_config(self, feature_registry: FeatureRegistry) -> Config:
        """Returns the configuration of the workspace.

        Raises CommandError in the following cases:
        - `.normalbox` cannot be opened, is a symbolic link or is not a
          directory.
        - The configuration cannot be opened, is a symbolic link or is not a
          regular file.
        - The configuration is larger than MAX_CONFIG_BYTES bytes or is not
          valid.
        - The configuration names a feature that is not in `feature_registry`.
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
        config = parse_config(config_file.data)
        # TODO: Check the names when the features of the workspace are
        # resolved, which also needs the registry.
        check_feature_names("features", config.features, feature_registry=feature_registry)
        return config

    def issue_token(self) -> str:
        """Returns a new connection token, which replaces the old one on disk."""
        return tokens.issue_token(self.runtime_dir)

    def remove_token(self) -> None:
        """Removes the connection token of the workspace, if it exists."""
        tokens.remove_token(self.runtime_dir)

    def reserve_port(self) -> int:
        """Returns the host port of the editor, and reserves it on first use."""
        return reserve_port(make_app_state_home(), self.name)
