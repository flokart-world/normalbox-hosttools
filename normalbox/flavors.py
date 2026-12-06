"""Defines the flavors that `trust.yaml` holds, and parses them."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from types import MappingProxyType

from .errors import CommandError
from .feature_names import check_integrated_feature_names, parse_feature_names
from .features.base import FeatureRegistry
from .parsing import MappingReader, check_keys, entry_context

DEFAULT_FLAVOR_NAME = "default"

_NO_FEATURES: frozenset[str] = frozenset()
_NO_CONFIGURATIONS: Mapping[str, object] = MappingProxyType({})


@dataclass(frozen=True)
class Flavor:
    """An app and the features that a workspace uses, with their settings."""

    # The name of the feature whose app the workspace uses.
    app_name: str
    # The features that the flavor lists directly, not in the configuration
    # of another feature.
    features: frozenset[str] = _NO_FEATURES
    # The configurations that the flavor gives, by the name of the feature.
    # The flavor also holds the configuration of a feature that it does not
    # add, because `config.yaml` can add the feature.
    configurations: Mapping[str, object] = _NO_CONFIGURATIONS

    def __post_init__(self) -> None:
        object.__setattr__(self, "configurations", MappingProxyType(dict(self.configurations)))


def _parse_app(context: str, value: object, feature_registry: FeatureRegistry) -> str:
    app_names = sorted(
        name for name in feature_registry if feature_registry.find_app(name) is not None
    )
    if not isinstance(value, str) or value not in app_names:
        raise CommandError(f"{context} must be one of: {', '.join(app_names)}")
    return value


def _parse_configurations(
    context: str, value: object, feature_registry: FeatureRegistry
) -> dict[str, object]:
    """Returns the configurations that the mapping `value` gives, by the name of the feature.

    A key whose value is null gives no configuration. Raises CommandError
    when a configuration names a feature that is not in `feature_registry`,
    or a feature that has no integration with the feature of the
    configuration.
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
        configurations[name] = parse_configuration(configuration_context, item)
    # The check runs after the loop, so that integrated_feature_names_by_key
    # receives all the configurations, whatever the order of the keys.
    for name in configurations:
        names_by_key = feature_registry[name].integrated_feature_names_by_key(configurations)
        for key, names in names_by_key.items():
            check_integrated_feature_names(
                entry_context(entry_context(context, key=name), key=key),
                names,
                target=name,
                feature_registry=feature_registry,
            )
    return configurations


def parse_flavor(name: str, value: object, feature_registry: FeatureRegistry) -> Flavor:
    """Returns the flavor `name` that the mapping `value` describes.

    The key `app` is required. A missing or null `features` or
    `configurations` gives none.

    Raises CommandError when `value` is not a valid flavor.
    """
    with MappingReader(f"flavors.{name}", value) as reader:
        return Flavor(
            app_name=reader.required(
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
