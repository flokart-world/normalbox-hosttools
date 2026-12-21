from dataclasses import dataclass
from pathlib import Path

from . import docker_names, tokens
from .app_endpoint import AppEndpoint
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
from .terminal_text import quote_untrusted_path
from .trust import WorkspaceGrant

WORKSPACE_DIR_VAR = "NORMALBOX_WORKSPACE_DIR"

NORMALBOX_DIR_NAME = ".normalbox"
# The copy is written in the runtime directory, which is often a small
# tmpfs that the session of the user shares. The definition of an image
# needs little more than a few scripts and configuration files.
NORMALBOX_COPY_QUOTA = CopyQuota(max_bytes=64 * 1024 * 1024, max_entries=10_000, max_depth=16)


@dataclass(frozen=True)
class Workspace:
    grant: WorkspaceGrant

    def __post_init__(self) -> None:
        if differs_from_real_path(self.grant.path):
            raise ValueError(f"{self.grant.path} is not a real path")

    @property
    def root(self) -> Path:
        return self.grant.path

    @property
    def name(self) -> str:
        return self.grant.name

    @property
    def container_root(self) -> str:
        return f"/workspaces/{self.name}"

    @property
    def project(self) -> str:
        return docker_names.project_name(self.name)

    def docker_volume_name(self, volume_name: str) -> str:
        """Returns the name that Docker has for the volume `volume_name` of the workspace."""
        return docker_names.workspace_volume_name(workspace_name=self.name, volume_name=volume_name)

    def docker_feature_volume_name(self, *, feature_name: str, volume_name: str) -> str:
        """Returns the name that Docker has for the volume `volume_name` of a feature."""
        return docker_names.feature_volume_name(
            workspace_name=self.name, feature_name=feature_name, volume_name=volume_name
        )

    @property
    def app_host(self) -> str:
        return f"{self.name}.localhost"

    def app_endpoint(self, *, gateway_port: int) -> AppEndpoint:
        return AppEndpoint(app_host=self.app_host, gateway_port=gateway_port)

    @property
    def state_dir(self) -> Path:
        return hosttools_state_dir() / self.name

    @property
    def runtime_dir(self) -> Path:
        base = hosttools_runtime_dir()
        if base is None:
            return self.state_dir / "run"
        return base / self.name

    @property
    def token_path(self) -> Path:
        return tokens.token_path(self.runtime_dir)

    def copy_normalbox_dir(self, target: Path) -> None:
        normalbox_dir = self.root / NORMALBOX_DIR_NAME
        with open_directory(normalbox_dir) as dir_fd:
            copy_directory(
                dir_fd, source_path=normalbox_dir, target_dir=target, quota=NORMALBOX_COPY_QUOTA
            )

    def load_guest_config(self) -> GuestConfig:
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
                raise CommandError(f"{quote_untrusted_path(normalbox_dir)}: {read_error}") from None
        return parse_guest_config(config_file.data)

    def issue_token(self) -> str:
        return tokens.issue_token(self.runtime_dir)

    def remove_token(self) -> None:
        tokens.remove_token(self.runtime_dir)

    def reserve_gateway_port(self) -> int:
        return reserve_port(hosttools_state_dir=make_hosttools_state_dir(), name=self.name)
