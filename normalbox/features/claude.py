import json
import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from .. import HOSTTOOLS_ROOT
from ..json_values import parse_json_object
from ..parsing import MappingReader, parse_path
from ..realm import Realm
from .base import (
    BindMount,
    ContainerContribution,
    ContainerRecipe,
    EnvHandle,
    EnvReservation,
    FlavorScopedFeature,
    GlobalScopedFeature,
    ImageLayer,
    RecipeSpec,
    UnscopedFeature,
)

_NAME = "claude"
_LAYER_SOURCE_DIR = HOSTTOOLS_ROOT / "image" / "features" / "claude"
GLOBAL_CONFIG_FILE_NAME = ".claude.json"
USER_SETTINGS_FILE_NAME = "settings.json"
_CONFIG_DIR_VAR = "CLAUDE_CONFIG_DIR"
_INSTRUCTIONS_FILE_NAME = "CLAUDE.md"
_PROJECTS_DIR_NAME = "projects"
_VOLUME_NAME = "claude"

DEFAULT_GLOBAL_SETTINGS: Mapping[str, object] = MappingProxyType(
    {
        # With copyOnSelect on, Claude Code 2.1.337 copies when the mouse
        # button is released. Chromium refuses that write when the button was
        # pressed more than 5 seconds before (kActivationLifespan,
        # https://chromium.googlesource.com/chromium/src/+/34405967ec5e88b04d0374c76af145717674aabc/third_party/blink/public/common/frame/user_activation_state.h#23).
        # With copyOnSelect off, ctrl+c copies.
        "copyOnSelect": False,
        # The settings reference of Claude Code
        # (https://code.claude.com/docs/en/settings-reference) did not list
        # this setting on 2026-12-06. Without it, `claude doctor` of Claude
        # Code 2.1.337 warns "Running native installation but config install
        # method is 'not set'" in a new volume. The installer writes the
        # setting, but not into this file.
        "installMethod": "native",
    }
)


@dataclass(frozen=True, kw_only=True)
class ClaudeGlobalConfiguration:
    # The directory on the host whose CLAUDE.md and projects the container
    # shares.
    config_dir: Path | None = None


def _parse_global_configuration(value: object, *, context: str) -> ClaudeGlobalConfiguration:
    defaults = ClaudeGlobalConfiguration()
    with MappingReader(context=context, value=value) as reader:
        return ClaudeGlobalConfiguration(
            config_dir=reader.optional(
                key="config_dir", parse=parse_path, default=defaults.config_dir
            ),
        )


@dataclass(frozen=True, kw_only=True)
class ClaudeFlavorConfiguration:
    # The settings of $CLAUDE_CONFIG_DIR/.claude.json.
    global_settings: Mapping[str, object] = field(default_factory=dict)
    # The settings of $CLAUDE_CONFIG_DIR/settings.json.
    user_settings: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "global_settings", MappingProxyType(dict(self.global_settings)))
        object.__setattr__(self, "user_settings", MappingProxyType(dict(self.user_settings)))


def _parse_flavor_configuration(value: object, *, context: str) -> ClaudeFlavorConfiguration:
    defaults = ClaudeFlavorConfiguration()
    with MappingReader(context=context, value=value) as reader:
        return ClaudeFlavorConfiguration(
            global_settings=reader.optional(
                key="global", parse=parse_json_object, default=defaults.global_settings
            ),
            user_settings=reader.optional(
                key="user", parse=parse_json_object, default=defaults.user_settings
            ),
        )


def _write_json(settings: Mapping[str, object], *, path: Path) -> None:
    content = json.dumps(dict(settings), indent=2, sort_keys=True)
    path.write_text(content + "\n", encoding="utf-8")


class ClaudeImageLayer(ImageLayer):
    """The layer that installs Claude Code, with its initial .claude.json and settings.json."""

    def __init__(self, configuration: ClaudeFlavorConfiguration) -> None:
        self._configuration = configuration

    def write_context(self, *, directory: Path) -> None:
        """Writes the Dockerfile, the initial .claude.json and settings.json into `directory`.

        The file .claude.json holds DEFAULT_GLOBAL_SETTINGS with the global
        settings of the configuration of claude over them. The file
        settings.json holds the user settings of the configuration, and is
        an empty object without them. Each file has the same bytes for the
        same settings, in any order of their keys, so the build cache of
        Docker stays until a setting changes.
        """
        shutil.copyfile(_LAYER_SOURCE_DIR / "Dockerfile", directory / "Dockerfile")
        _write_json(
            {**DEFAULT_GLOBAL_SETTINGS, **self._configuration.global_settings},
            path=directory / GLOBAL_CONFIG_FILE_NAME,
        )
        _write_json(self._configuration.user_settings, path=directory / USER_SETTINGS_FILE_NAME)


def _workspace_projects_dir_name(container_root: str) -> str:
    # Claude Code 2.1.337 names the directory after the working directory,
    # with each character other than a letter or a digit replaced by '-'. It
    # shortens a name that is longer than 200 characters. The path of the
    # workspace in the container is at most 75 characters long, because
    # entry_names.py limits the name of a workspace to 63 characters.
    return re.sub(r"[^a-zA-Z0-9]", "-", container_root)


class ClaudeContainerRecipe(ContainerRecipe):
    """The volume of the state of Claude Code, and the files that the host shares with it."""

    def __init__(
        self, *, configuration: ClaudeGlobalConfiguration, container_config_dir_handle: EnvHandle
    ) -> None:
        self._configuration = configuration
        self._container_config_dir_handle = container_config_dir_handle

    def contribute(self, spec: RecipeSpec) -> ContainerContribution:
        """Returns the volume of ~/.claude and CLAUDE_CONFIG_DIR, with the files of the host.

        When the configuration in the global scope has config_dir, which is a
        directory on the host, the container also gets the directory of the
        transcripts of the workspace in projects of that directory, and
        CLAUDE.md when that directory has it. Without config_dir, a warning
        takes their place.
        """
        host_config_dir = self._configuration.config_dir
        container_config_dir = f"{spec.container_home}/.claude"
        env = {
            # Claude Code 2.1.337 keeps .claude.json in this directory instead
            # of the home directory. The home directory is not a volume, so
            # its content is lost when the container is removed.
            self._container_config_dir_handle: container_config_dir
        }
        volumes = {_VOLUME_NAME: container_config_dir}
        if host_config_dir is None:
            return ContainerContribution(
                env=env,
                volumes=volumes,
                warnings=(
                    f"feature {_NAME} has no config_dir in the global scope, so"
                    f" {_INSTRUCTIONS_FILE_NAME} and {_PROJECTS_DIR_NAME} of Claude Code are"
                    " not shared",
                ),
            )
        bind_mounts = []
        instructions = host_config_dir / _INSTRUCTIONS_FILE_NAME
        if instructions.is_file():
            # The file is mounted read-only, because an attacker in the box who
            # writes it could give instructions to the AI of every other
            # workspace.
            bind_mounts.append(
                BindMount(
                    source=instructions,
                    target=f"{container_config_dir}/{_INSTRUCTIONS_FILE_NAME}",
                    read_only=True,
                )
            )
        # Only the directory of this workspace is shared, so that an attacker
        # in the box cannot change the transcripts that the AI of another
        # workspace reads. The transcripts of a working directory outside the
        # workspace, such as the working directory of a `claude -p` run, stay
        # in the volume of ~/.claude, and the host does not receive them.
        workspace_projects_dir_name = _workspace_projects_dir_name(spec.container_root)
        shared_projects_dir = host_config_dir / _PROJECTS_DIR_NAME / workspace_projects_dir_name
        bind_mounts.append(
            BindMount(
                source=shared_projects_dir,
                target=f"{container_config_dir}/{_PROJECTS_DIR_NAME}/{workspace_projects_dir_name}",
            )
        )
        return ContainerContribution(
            env=env,
            volumes=volumes,
            bind_mounts=tuple(bind_mounts),
            host_directories=(shared_projects_dir,),
        )


@dataclass(frozen=True, kw_only=True)
class ClaudeFlavorScopedFeature(FlavorScopedFeature):
    """The feature claude with its configuration in a flavor."""

    global_scoped_feature: "ClaudeGlobalScopedFeature"
    configuration: ClaudeFlavorConfiguration

    def image_layer(self) -> ImageLayer:
        return ClaudeImageLayer(self.configuration)

    def container_recipe(self) -> ContainerRecipe:
        return ClaudeContainerRecipe(
            configuration=self.global_scoped_feature.configuration,
            container_config_dir_handle=self.global_scoped_feature.container_config_dir_handle,
        )


@dataclass(frozen=True, kw_only=True)
class ClaudeGlobalScopedFeature(GlobalScopedFeature):
    """The feature claude with its configuration in the global scope."""

    configuration: ClaudeGlobalConfiguration
    container_config_dir_handle: EnvHandle

    def scope_to_flavor(self, *, config: object, context: str) -> ClaudeFlavorScopedFeature:
        return ClaudeFlavorScopedFeature(
            global_scoped_feature=self,
            configuration=_parse_flavor_configuration(config, context=context),
        )


class ClaudeUnscopedFeature(UnscopedFeature):
    """Claude Code."""

    name = _NAME
    # The guest may request the feature, because trust.yaml decides whether
    # the feature shares files of the host.
    allowed_initiators = frozenset({Realm.HOST, Realm.GUEST})

    def __init__(self, reservation: EnvReservation) -> None:
        self._container_config_dir_handle = reservation.reserve(_CONFIG_DIR_VAR)

    def scope_globally(self, *, config: object, context: str) -> ClaudeGlobalScopedFeature:
        """Returns the feature with the configuration `config` in the global scope.

        Raises CommandError when `config` is not a valid configuration.
        """
        return ClaudeGlobalScopedFeature(
            unscoped_feature=self,
            configuration=_parse_global_configuration(config, context=context),
            container_config_dir_handle=self._container_config_dir_handle,
        )
