import shutil
from abc import abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import cast

from ...configuration_scope import ConfigurationScope, check_no_configuration
from ...feature_selection import parse_unchecked_feature_names
from ...json_values import parse_json_object
from ...parsing import MappingReader
from ...realm import Realm
from ..base import (
    App,
    ConfigurationParser,
    ContainerContribution,
    ContainerRecipe,
    EnvHandle,
    EnvReservation,
    GlobalScopedFeature,
    ImageLayer,
    Integration,
    LayerSpec,
    RecipeSpec,
    UnscopedFeature,
)
from . import LAYER_SOURCE_DIR, harness, serve_web
from .extensions import parse_extension_ids
from .release import select_vscode_release

_NAME = "vscode"
_FEATURES_KEY = "features"
_EXTENSIONS_VAR = "NORMALBOX_VSCODE_EXTENSIONS"
_APP_SCRIPT_NAME = "app.sh"
_APP_SCRIPT = f"/usr/local/lib/normalbox/vscode/{_APP_SCRIPT_NAME}"
# The layer sets these variables in the image. They are reserved, because the
# environment of the container would replace the values of the image.
_IMAGE_ENV_NAMES = ("NORMALBOX_VSCODE_COMMIT", "NORMALBOX_VSCODE_HARNESS_ID")


@dataclass(frozen=True, kw_only=True)
class VscodeFlavorConfiguration:
    # The features whose integrations with vscode apply.
    features: frozenset[str] = frozenset()
    # The extensions that no integration adds.
    extensions: tuple[str, ...] = ()
    # The values of the settings of VS Code that apply until the user sets
    # them in VS Code.
    settings: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "settings", MappingProxyType(dict(self.settings)))


def _parse_flavor_configuration(value: object, *, context: str) -> VscodeFlavorConfiguration:
    defaults = VscodeFlavorConfiguration()
    with MappingReader(context=context, value=value) as reader:
        return VscodeFlavorConfiguration(
            features=reader.optional(
                key=_FEATURES_KEY, parse=parse_unchecked_feature_names, default=defaults.features
            ),
            extensions=reader.optional(
                key="extensions", parse=parse_extension_ids, default=defaults.extensions
            ),
            settings=reader.optional(
                key="settings", parse=parse_json_object, default=defaults.settings
            ),
        )


def find_vscode_flavor_configuration(
    flavor_configurations: Mapping[str, object],
) -> VscodeFlavorConfiguration:
    """Returns the configuration of vscode in `flavor_configurations`.

    `flavor_configurations` maps the name of a feature to its configuration
    in a flavor. Returns the default configuration when
    `flavor_configurations` has none for vscode.
    """
    # The registry holds 1 feature for each name, and the parser of vscode
    # gives each configuration under its name.
    return cast(
        VscodeFlavorConfiguration, flavor_configurations.get(_NAME, VscodeFlavorConfiguration())
    )


class VscodeImageLayer(ImageLayer):
    """The layer that installs the CLI of VS Code, the harness and the script of the app."""

    def build_args(self, spec: LayerSpec) -> Mapping[str, str]:
        """Returns the build args of the CLI of a release and of the id of the harness.

        The release is the newest stable release, which the call selects from
        the update service.

        Raises CommandError when no release can be selected.
        """
        release = select_vscode_release()
        return {
            "VSCODE_COMMIT": release.commit,
            "VSCODE_CLI_URL": release.cli_url,
            "VSCODE_CLI_SHA256": release.cli_sha256,
            "HARNESS_ID": harness.extension_id(),
        }

    def write_context(self, *, directory: Path, spec: LayerSpec) -> None:
        """Writes the Dockerfile, the script of the app and the harness into `directory`.

        The harness gives the settings of the configuration of vscode as
        defaults.
        """
        for name in ("Dockerfile", _APP_SCRIPT_NAME):
            shutil.copyfile(LAYER_SOURCE_DIR / name, directory / name)
        harness.write_vsix(
            directory=directory,
            settings=find_vscode_flavor_configuration(spec.flavor_configurations).settings,
        )


class VscodeApp(App):
    """VS Code as serve-web, which installs the harness and the extensions in its server."""

    def command(self) -> tuple[str, ...]:
        return (_APP_SCRIPT,)

    def window_url(self, port: int) -> str:
        return serve_web.server_url(port=port)

    def token_url(self, *, port: int, token: str) -> str:
        return serve_web.token_url(port=port, token=token)

    def responds(self, *, port: int, token: str) -> bool:
        return serve_web.responds(port=port, token=token)


class VscodeIntegration(Integration):
    """An integration that adds extensions to vscode."""

    target = _NAME

    @property
    @abstractmethod
    def extensions(self) -> tuple[str, ...]: ...


def collect_vscode_extensions(
    *, integrations: Iterable[Integration], flavor_configurations: Mapping[str, object]
) -> tuple[str, ...]:
    """Returns the IDs of the extensions that vscode installs.

    The extensions come from the integrations with vscode in `integrations`,
    in their order, and then from the configuration of vscode in
    `flavor_configurations`, the configurations in a flavor.
    """
    integrated = (
        extension
        for integration in integrations
        if isinstance(integration, VscodeIntegration)
        for extension in integration.extensions
    )
    configured = find_vscode_flavor_configuration(flavor_configurations).extensions
    return (*integrated, *configured)


class VscodeContainerRecipe(ContainerRecipe):
    """The volumes of the CLI and the server of VS Code, and the extensions that it installs."""

    def __init__(self, extensions_handle: EnvHandle) -> None:
        self._extensions_handle = extensions_handle

    def contribute(self, spec: RecipeSpec) -> ContainerContribution:
        """Returns the volumes of the CLI and the server, and NORMALBOX_VSCODE_EXTENSIONS.

        The volumes are ~/.vscode/cli and ~/.vscode-server.
        """
        extensions = collect_vscode_extensions(
            integrations=spec.integrations, flavor_configurations=spec.flavor_configurations
        )
        # FIXME: Remove old servers from the volume of the server. A run with a
        # new commit makes the box download a new server, and the old ones stay.
        return ContainerContribution(
            env={self._extensions_handle: " ".join(extensions)},
            volumes={
                "vscode-cli": f"{spec.container_home}/.vscode/cli",
                "vscode-server": f"{spec.container_home}/.vscode-server",
            },
        )


@dataclass(frozen=True, kw_only=True)
class VscodeGlobalScopedFeature(GlobalScopedFeature):
    """The feature vscode in the global scope, where it takes no configuration."""

    extensions_handle: EnvHandle

    def flavor_configuration_parser(self) -> ConfigurationParser:
        return _parse_flavor_configuration

    def image_layer(self) -> ImageLayer:
        return VscodeImageLayer()

    def container_recipe(self) -> ContainerRecipe:
        return VscodeContainerRecipe(self.extensions_handle)

    def integrated_feature_names_by_key(
        self, flavor_configurations: Mapping[str, object]
    ) -> Mapping[str, frozenset[str]]:
        return {_FEATURES_KEY: find_vscode_flavor_configuration(flavor_configurations).features}


class VscodeUnscopedFeature(UnscopedFeature):
    """VS Code, which runs as serve-web and which a window of Chrome shows."""

    name = _NAME
    # The feature is the app of a flavor, so the guest has no need to
    # request it.
    allowed_initiators = frozenset({Realm.HOST})

    def __init__(self, reservation: EnvReservation) -> None:
        self._extensions_handle = reservation.reserve(_EXTENSIONS_VAR)
        for env_name in _IMAGE_ENV_NAMES:
            reservation.reserve(env_name)

    def app(self) -> App:
        return VscodeApp()

    def scope_globally(self, *, config: object, context: str) -> VscodeGlobalScopedFeature:
        """Returns the feature in the global scope.

        Raises CommandError when `config` is not an empty mapping, because
        the feature takes no configuration in the global scope.
        """
        check_no_configuration(
            config, context=context, feature_name=_NAME, scope=ConfigurationScope.GLOBAL
        )
        return VscodeGlobalScopedFeature(
            unscoped_feature=self, extensions_handle=self._extensions_handle
        )
