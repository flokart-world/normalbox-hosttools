"""Defines a flavor that `trust.yaml` holds, and parses it."""

from collections.abc import Mapping
from dataclasses import dataclass

from .errors import CommandError
from .feature_selection import check_initiator, check_integrated_feature_names, parse_feature_names
from .features.base import FlavorScopedFeatureRegistry, GlobalScopedFeatureRegistry
from .parsing import MappingReader, check_mapping, entry_context
from .realm import Realm

DEFAULT_FLAVOR_NAME = "default"

_CONFIGURATIONS_KEY = "configurations"
_NO_FEATURES: frozenset[str] = frozenset()


@dataclass(frozen=True, kw_only=True)
class Flavor:
    """An app and the features that a workspace uses, with their settings."""

    # The name of the feature whose app the workspace uses.
    app_name: str
    # The features that the flavor lists directly, not in the configuration
    # of another feature.
    features: frozenset[str] = _NO_FEATURES
    flavor_scoped_feature_registry: FlavorScopedFeatureRegistry


def _parse_app(
    value: object, *, context: str, global_scoped_feature_registry: GlobalScopedFeatureRegistry
) -> str:
    app_names = sorted(
        name
        for name in global_scoped_feature_registry
        if global_scoped_feature_registry.find_app(name) is not None
    )
    if not isinstance(value, str) or value not in app_names:
        raise CommandError(f"{context} must be one of: {', '.join(app_names)}")
    check_initiator(
        Realm.HOST,
        context=context,
        names=(value,),
        scoped_feature_registry=global_scoped_feature_registry,
    )
    return value


def _parse_features(
    value: object, *, context: str, global_scoped_feature_registry: GlobalScopedFeatureRegistry
) -> frozenset[str]:
    names = parse_feature_names(
        value, context=context, global_scoped_feature_registry=global_scoped_feature_registry
    )
    check_initiator(
        Realm.HOST,
        context=context,
        names=names,
        scoped_feature_registry=global_scoped_feature_registry,
    )
    return names


def _scope_features_to_flavor(
    configs: Mapping[str, object],
    *,
    context: str,
    global_scoped_feature_registry: GlobalScopedFeatureRegistry,
) -> FlavorScopedFeatureRegistry:
    """Returns each feature with its configuration in `configs`, the configurations of a flavor.

    `configs` maps the name of a feature to its configuration, as trust.yaml
    gives it at the place `context`. Raises CommandError in the following
    cases:
    - A feature rejects its configuration.
    - A configuration names a feature that has no integration with the
      feature of the configuration, or that does not allow the realm HOST to
      enable it.
    """
    flavor_scoped_feature_registry = FlavorScopedFeatureRegistry(
        global_scoped_feature_registry=global_scoped_feature_registry,
        configs=configs,
        context=context,
    )
    for name, feature in flavor_scoped_feature_registry.items():
        for key, names in feature.integrated_feature_names_by_key().items():
            names_context = entry_context(context=entry_context(context=context, key=name), key=key)
            check_integrated_feature_names(
                names,
                context=names_context,
                target=name,
                global_scoped_feature_registry=global_scoped_feature_registry,
            )
            check_initiator(
                Realm.HOST,
                context=names_context,
                names=names,
                scoped_feature_registry=global_scoped_feature_registry,
            )
    return flavor_scoped_feature_registry


def _flavor_context(name: str) -> str:
    return f"flavors.{name}"


def parse_flavor(
    value: object,
    *,
    name: str,
    global_scoped_feature_registry: GlobalScopedFeatureRegistry,
) -> Flavor:
    """Returns the flavor `name` that the mapping `value` describes.

    The flavor can use the features of `global_scoped_feature_registry`.

    The key `app` is required. A missing or null `features` gives none. A
    missing or null `configurations` gives an empty mapping to each feature.

    Raises CommandError when `value` is not a valid flavor, or when the flavor
    enables a feature that does not allow the realm HOST to enable it.
    """
    flavor_context = _flavor_context(name)
    with MappingReader(context=flavor_context, value=value) as reader:
        return Flavor(
            app_name=reader.required(
                key="app",
                parse=lambda item, *, context: _parse_app(
                    item,
                    context=context,
                    global_scoped_feature_registry=global_scoped_feature_registry,
                ),
            ),
            features=reader.optional(
                key="features",
                parse=lambda item, *, context: _parse_features(
                    item,
                    context=context,
                    global_scoped_feature_registry=global_scoped_feature_registry,
                ),
                default=_NO_FEATURES,
            ),
            flavor_scoped_feature_registry=_scope_features_to_flavor(
                reader.optional(key=_CONFIGURATIONS_KEY, parse=check_mapping, default={}),
                context=entry_context(context=flavor_context, key=_CONFIGURATIONS_KEY),
                global_scoped_feature_registry=global_scoped_feature_registry,
            ),
        )
