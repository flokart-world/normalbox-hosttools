from abc import abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import cast

from ..feature_names import parse_unchecked_feature_names
from ..json_values import parse_json_object
from ..parsing import MappingReader
from ..vscode_extensions import parse_extension_ids
from .base import ConfigurationParser, Feature, Integration

_NAME = "vscode"
_FEATURES_KEY = "features"


@dataclass(frozen=True)
class VscodeConfiguration:
    # The features whose integrations with vscode apply.
    features: frozenset[str] = frozenset()
    # The extensions that no integration adds.
    extensions: tuple[str, ...] = ()
    # The values of the settings of VS Code that apply until the user sets
    # them in VS Code.
    settings: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "settings", MappingProxyType(dict(self.settings)))


def _parse_configuration(context: str, value: object) -> VscodeConfiguration:
    defaults = VscodeConfiguration()
    with MappingReader(context, value) as reader:
        return VscodeConfiguration(
            features=reader.optional(
                _FEATURES_KEY, parse=parse_unchecked_feature_names, default=defaults.features
            ),
            extensions=reader.optional(
                "extensions", parse=parse_extension_ids, default=defaults.extensions
            ),
            settings=reader.optional(
                "settings", parse=parse_json_object, default=defaults.settings
            ),
        )


def find_vscode_configuration(configurations: Mapping[str, object]) -> VscodeConfiguration:
    """Returns the configuration of vscode in `configurations`.

    `configurations` maps the name of a feature to its configuration. Returns
    the default configuration when `configurations` has none for vscode.
    """
    # The registry holds 1 feature for each name, and the parser of vscode
    # gives each configuration under its name.
    return cast(VscodeConfiguration, configurations.get(_NAME, VscodeConfiguration()))


class VscodeFeature(Feature):
    """VS Code, which runs as serve-web and shows in the editor window."""

    name = _NAME
    can_be_app = True

    def configuration_parser(self) -> ConfigurationParser:
        return _parse_configuration

    def integrated_feature_names_by_key(
        self, configurations: Mapping[str, object]
    ) -> Mapping[str, frozenset[str]]:
        return {_FEATURES_KEY: find_vscode_configuration(configurations).features}


class VscodeIntegration(Integration):
    """An integration that adds extensions to vscode."""

    target = VscodeFeature.name

    @property
    @abstractmethod
    def extensions(self) -> tuple[str, ...]: ...


def collect_vscode_extensions(
    integrations: Iterable[Integration], configurations: Mapping[str, object]
) -> tuple[str, ...]:
    """Returns the IDs of the extensions that vscode installs.

    The extensions come from the integrations with vscode in `integrations`,
    in their order, and then from the configuration of vscode in
    `configurations`.
    """
    integrated = (
        extension
        for integration in integrations
        if isinstance(integration, VscodeIntegration)
        for extension in integration.extensions
    )
    configured = find_vscode_configuration(configurations).extensions
    return (*integrated, *configured)
