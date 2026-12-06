"""Defines the flavors that `trust.yaml` holds, and parses them."""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .errors import CommandError
from .feature_configurations import ConfigurationScope, parse_feature_configurations
from .feature_names import check_initiator, check_integrated_feature_names, parse_feature_names
from .features.base import FeatureRegistry
from .parsing import MappingReader, entry_context
from .realms import Realm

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
    check_initiator(context, (value,), initiator=Realm.HOST, feature_registry=feature_registry)
    return value


def _parse_features(
    context: str, value: object, feature_registry: FeatureRegistry
) -> frozenset[str]:
    names = parse_feature_names(context, value, feature_registry=feature_registry)
    check_initiator(context, names, initiator=Realm.HOST, feature_registry=feature_registry)
    return names


def _parse_configurations(
    context: str, value: object, feature_registry: FeatureRegistry
) -> dict[str, object]:
    """Returns the configurations in the flavor that the mapping `value` gives.

    The result maps the name of a feature to its configuration. Raises
    CommandError in the cases of parse_feature_configurations, and when a
    configuration names a feature that has no integration with the feature
    of the configuration or that does not allow the realm HOST to enable it.
    """
    configurations = parse_feature_configurations(
        context, value, feature_registry=feature_registry, scope=ConfigurationScope.FLAVOR
    )
    # The check runs after all the configurations are parsed, so that
    # integrated_feature_names_by_key receives all the configurations,
    # whatever the order of the keys.
    for name in configurations:
        names_by_key = feature_registry[name].integrated_feature_names_by_key(configurations)
        for key, names in names_by_key.items():
            names_context = entry_context(entry_context(context, key=name), key=key)
            check_integrated_feature_names(
                names_context, names, target=name, feature_registry=feature_registry
            )
            check_initiator(
                names_context, names, initiator=Realm.HOST, feature_registry=feature_registry
            )
    return configurations


def _flavor_context(name: str) -> str:
    return f"flavors.{name}"


def parse_flavor(name: str, value: object, feature_registry: FeatureRegistry) -> Flavor:
    """Returns the flavor `name` that the mapping `value` describes.

    The key `app` is required. A missing or null `features` or
    `configurations` gives none.

    Raises CommandError when `value` is not a valid flavor, or when the flavor
    enables a feature that does not allow the realm HOST to enable it.
    """
    with MappingReader(_flavor_context(name), value) as reader:
        return Flavor(
            app_name=reader.required(
                "app", parse=lambda context, item: _parse_app(context, item, feature_registry)
            ),
            features=reader.optional(
                "features",
                parse=lambda context, item: _parse_features(context, item, feature_registry),
                default=_NO_FEATURES,
            ),
            configurations=reader.optional(
                "configurations",
                parse=lambda context, item: _parse_configurations(context, item, feature_registry),
                default=_NO_CONFIGURATIONS,
            ),
        )


def check_flavor_across_scopes(
    name: str,
    flavor: Flavor,
    *,
    global_configurations: Mapping[str, object],
    feature_registry: FeatureRegistry,
) -> None:
    """Calls the check across the scopes of each feature that `flavor` configures.

    `name` is the name of the flavor, and `global_configurations` maps the
    name of a feature to its configuration in the global scope. Each
    configuration of `flavor` must come from a feature in
    `feature_registry`. Raises CommandError when a check fails.
    """
    configurations_context = entry_context(_flavor_context(name), key="configurations")
    for feature_name, configuration in flavor.configurations.items():
        feature_registry[feature_name].check_across_scopes(
            entry_context(configurations_context, key=feature_name),
            flavor_configuration=configuration,
            global_configuration=global_configurations.get(feature_name),
        )
