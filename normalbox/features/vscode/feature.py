import shutil
from abc import abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from ...app_endpoint import AppEndpoint
from ...configuration_scope import ConfigurationScope, check_no_configuration
from ...feature_selection import parse_unchecked_feature_names
from ...json_values import parse_json_object
from ...parsing import MappingReader
from ...realm import Realm
from ..base import (
    App,
    ContainerContribution,
    ContainerRecipe,
    EnvHandle,
    EnvReservation,
    FlavorScopedFeature,
    GlobalScopedFeature,
    ImageLayer,
    Integration,
    NameEffect,
    RecipeSpec,
    UnscopedFeature,
    WorkspaceVolumeMount,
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
    features: frozenset[str] = frozenset()
    extensions: tuple[str, ...] = ()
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


class VscodeImageLayer(ImageLayer):
    def __init__(self, settings: Mapping[str, object]) -> None:
        self._settings = settings

    def build_args(self) -> Mapping[str, str]:
        release = select_vscode_release()
        return {
            "VSCODE_COMMIT": release.commit,
            "VSCODE_CLI_URL": release.cli_url,
            "VSCODE_CLI_SHA256": release.cli_sha256,
            "HARNESS_ID": harness.extension_id(),
        }

    def write_context(self, *, directory: Path) -> None:
        for name in ("Dockerfile", _APP_SCRIPT_NAME):
            shutil.copyfile(LAYER_SOURCE_DIR / name, directory / name)
        harness.write_vsix(directory=directory, settings=self._settings)


class VscodeApp(App):
    def command(self) -> tuple[str, ...]:
        return (_APP_SCRIPT,)

    def window_url(self, endpoint: AppEndpoint) -> str:
        return endpoint.app_url

    def token_url(self, *, endpoint: AppEndpoint, token: str) -> str:
        return serve_web.token_url(endpoint=endpoint, token=token)

    def find_response_failure(self, *, endpoint: AppEndpoint, token: str) -> str | None:
        return serve_web.find_response_failure(endpoint=endpoint, token=token)


class VscodeIntegration(Integration):
    """An integration that adds extensions to vscode."""

    target = _NAME

    @property
    @abstractmethod
    def extensions(self) -> tuple[str, ...]: ...


def collect_vscode_extensions(
    *, integrations: Iterable[Integration], configured_extensions: Iterable[str]
) -> tuple[str, ...]:
    integrated = (
        extension
        for integration in integrations
        if isinstance(integration, VscodeIntegration)
        for extension in integration.extensions
    )
    return (*integrated, *configured_extensions)


class VscodeContainerRecipe(ContainerRecipe):
    def __init__(
        self, *, configured_extensions: tuple[str, ...], extensions_handle: EnvHandle
    ) -> None:
        self._configured_extensions = configured_extensions
        self._extensions_handle = extensions_handle

    def contribute(self, spec: RecipeSpec) -> ContainerContribution:
        extensions = collect_vscode_extensions(
            integrations=spec.integrations, configured_extensions=self._configured_extensions
        )
        # FIXME: Remove old servers from the volume of the server. A run with a
        # new commit makes the box download a new server, and the old ones stay.
        return ContainerContribution(
            env={self._extensions_handle: " ".join(extensions)},
            mounts=(
                WorkspaceVolumeMount(name="cli", target=f"{spec.container_home}/.vscode/cli"),
                WorkspaceVolumeMount(name="server", target=f"{spec.container_home}/.vscode-server"),
            ),
        )


@dataclass(frozen=True, kw_only=True)
class VscodeFlavorScopedFeature(FlavorScopedFeature):
    global_scoped_feature: "VscodeGlobalScopedFeature"
    configuration: VscodeFlavorConfiguration

    def image_layer(self) -> ImageLayer:
        return VscodeImageLayer(self.configuration.settings)

    def container_recipe(self) -> ContainerRecipe:
        return VscodeContainerRecipe(
            configured_extensions=self.configuration.extensions,
            extensions_handle=self.global_scoped_feature.extensions_handle,
        )

    def integrated_feature_names_by_key(self) -> Mapping[str, frozenset[str]]:
        return {_FEATURES_KEY: self.configuration.features}


@dataclass(frozen=True, kw_only=True)
class VscodeGlobalScopedFeature(GlobalScopedFeature):
    extensions_handle: EnvHandle

    def paths_that_no_workspace_may_overlap(self) -> tuple[Path, ...]:
        return ()

    def scope_to_flavor(self, *, config: object, context: str) -> VscodeFlavorScopedFeature:
        return VscodeFlavorScopedFeature(
            global_scoped_feature=self,
            configuration=_parse_flavor_configuration(config, context=context),
        )


class VscodeUnscopedFeature(UnscopedFeature):
    name = _NAME
    # The feature is the app of a flavor, so the guest has no need to
    # request it.
    name_effects_by_realm = MappingProxyType({Realm.HOST: NameEffect.ENABLES})

    def __init__(self, reservation: EnvReservation) -> None:
        self._extensions_handle = reservation.reserve(_EXTENSIONS_VAR)
        for env_name in _IMAGE_ENV_NAMES:
            reservation.reserve(env_name)

    def app(self) -> App:
        return VscodeApp()

    def scope_globally(self, *, config: object, context: str) -> VscodeGlobalScopedFeature:
        check_no_configuration(
            config, context=context, feature_name=_NAME, scope=ConfigurationScope.GLOBAL
        )
        return VscodeGlobalScopedFeature(
            unscoped_feature=self, extensions_handle=self._extensions_handle
        )
