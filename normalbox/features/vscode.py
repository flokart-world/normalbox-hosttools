from abc import abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from types import MappingProxyType
from typing import cast

from ..feature_names import parse_integrated_feature_names
from ..json_values import parse_json_object
from ..parsing import MappingReader
from ..vscode_extensions import parse_extension_ids
from .base import ConfigurationParser, Feature, FeatureRegistry, Integration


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


def _parse_configuration(
    context: str, value: object, feature_registry: FeatureRegistry
) -> VscodeConfiguration:
    defaults = VscodeConfiguration()
    with MappingReader(context, value) as reader:
        return VscodeConfiguration(
            features=reader.optional(
                "features",
                parse=partial(
                    parse_integrated_feature_names,
                    target=VscodeFeature.name,
                    feature_registry=feature_registry,
                ),
                default=defaults.features,
            ),
            extensions=reader.optional(
                "extensions", parse=parse_extension_ids, default=defaults.extensions
            ),
            settings=reader.optional(
                "settings", parse=parse_json_object, default=defaults.settings
            ),
        )


class VscodeFeature(Feature):
    """VS Code, which runs as serve-web and shows in the editor window."""

    name = "vscode"
    can_be_app = True

    def configuration_parser(self) -> ConfigurationParser:
        return _parse_configuration


def find_vscode_configuration(configurations: Mapping[str, object]) -> VscodeConfiguration:
    """Returns the configuration of vscode in `configurations`.

    `configurations` maps the name of a feature to its configuration. Returns
    the default configuration when `configurations` has none for vscode.
    """
    # The registry holds 1 feature for each name, and the parser of vscode
    # gives each configuration under its name.
    return cast(VscodeConfiguration, configurations.get(VscodeFeature.name, VscodeConfiguration()))


class VscodeIntegration(Integration):
    """An integration that adds extensions to vscode."""

    target = VscodeFeature.name

    # TODO: Install the extensions. No code reads the extensions yet.
    @property
    @abstractmethod
    def extensions(self) -> tuple[str, ...]: ...
