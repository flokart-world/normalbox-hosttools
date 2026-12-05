"""Defines the flavors that `trust.yaml` holds, and parses them."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from types import MappingProxyType

from .errors import CommandError
from .feature_names import parse_feature_names
from .features.base import FeatureRegistry
from .features.vscode import VscodeFeature
from .parsing import MappingReader, check_keys, entry_context

DEFAULT_FLAVOR_NAME = "default"

_NO_FEATURES: frozenset[str] = frozenset()
_NO_CONFIGURATIONS: Mapping[str, object] = MappingProxyType({})


@dataclass(frozen=True)
class Flavor:
    """An app and the features that a workspace uses, with their settings."""

    app: str
    # The features that the flavor lists directly, not in the configuration
    # of another feature.
    features: frozenset[str] = _NO_FEATURES
    # TODO: Add a typed accessor for a configuration, when the reader of the
    # flavor is written.
    # The configurations that the flavor gives, by the name of the feature.
    # The flavor also holds the configuration of a feature that it does not
    # add, because `config.yaml` can add the feature.
    configurations: Mapping[str, object] = _NO_CONFIGURATIONS

    def __post_init__(self) -> None:
        object.__setattr__(self, "configurations", MappingProxyType(dict(self.configurations)))


# The flavor of a workspace whose trust.yaml defines no flavor `default`.
FALLBACK_FLAVOR = Flavor(app=VscodeFeature.name)


def _parse_app(context: str, value: object, feature_registry: FeatureRegistry) -> str:
    app_names = sorted(name for name, feature in feature_registry.items() if feature.can_be_app)
    if not isinstance(value, str) or value not in app_names:
        raise CommandError(f"{context} must be one of: {', '.join(app_names)}")
    return value


def _parse_configurations(
    context: str, value: object, feature_registry: FeatureRegistry
) -> dict[str, object]:
    """Returns the configurations that the mapping `value` gives, by the name of the feature.

    A key whose value is null gives no configuration.
    """
    mapping = check_keys(context, value, required=set(), optional=set(feature_registry))
    configurations = {}
    for name, item in mapping.items():
        if item is None:
            continue
        configuration_context = entry_context(context, key=name)
        parse_configuration = feature_registry[name].configuration_parser()
        if parse_configuration is None:
            raise CommandError(
                f"{configuration_context} is not allowed, because feature {name} has no settings"
            )
        configurations[name] = parse_configuration(configuration_context, item, feature_registry)
    return configurations


def parse_flavor(name: str, value: object, feature_registry: FeatureRegistry) -> Flavor:
    """Returns the flavor `name` that the mapping `value` describes.

    The key `app` is required. A missing or null `features` or
    `configurations` gives none.

    Raises CommandError when `value` is not a valid flavor.
    """
    with MappingReader(f"flavors.{name}", value) as reader:
        return Flavor(
            app=reader.required(
                "app", parse=lambda context, item: _parse_app(context, item, feature_registry)
            ),
            features=reader.optional(
                "features",
                parse=partial(parse_feature_names, feature_registry=feature_registry),
                default=_NO_FEATURES,
            ),
            configurations=reader.optional(
                "configurations",
                parse=lambda context, item: _parse_configurations(context, item, feature_registry),
                default=_NO_CONFIGURATIONS,
            ),
        )
