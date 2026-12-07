"""Defines a flavor that `trust.yaml` holds, and parses it."""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .configuration_scope import ConfigurationScope, check_no_configuration
from .errors import CommandError
from .feature_selection import check_initiator, check_integrated_feature_names, parse_feature_names
from .features.base import GlobalScopedFeatureRegistry
from .parsing import MappingReader, check_mapping, entry_context
from .realm import Realm

DEFAULT_FLAVOR_NAME = "default"

_NO_FEATURES: frozenset[str] = frozenset()
_NO_CONFIGURATIONS: Mapping[str, object] = MappingProxyType({})


@dataclass(frozen=True, kw_only=True)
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
        global_scoped_feature_registry=global_scoped_feature_registry,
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
        global_scoped_feature_registry=global_scoped_feature_registry,
    )
    return names


def _parse_configurations(
    value: object,
    *,
    context: str,
    global_scoped_feature_registry: GlobalScopedFeatureRegistry,
) -> dict[str, object]:
    """Returns the configurations in the flavor that the mapping `value` gives.

    The result maps the name of a feature to its configuration. A key whose
    value is null gives no configuration. A key that is not the name of a
    feature in `global_scoped_feature_registry` is ignored. Raises
    CommandError in the following cases:
    - `value` is not a mapping.
    - A configuration is not valid.
    - A feature takes no configuration in a flavor.
    - A configuration names a feature that has no integration with the
      feature of the configuration, or that does not allow the realm HOST to
      enable it.
    """
    mapping = check_mapping(value, context=context)
    configurations = {}
    for name, item in mapping.items():
        if name not in global_scoped_feature_registry:
            continue
        configuration_context = entry_context(context=context, key=name)
        parse_configuration = global_scoped_feature_registry[name].flavor_configuration_parser()
        if parse_configuration is None:
            check_no_configuration(
                item,
                context=configuration_context,
                feature_name=name,
                scope=ConfigurationScope.FLAVOR,
            )
        elif item is not None:
            configurations[name] = parse_configuration(item, context=configuration_context)
    # The check runs after all the configurations are parsed, so that
    # integrated_feature_names_by_key receives all the configurations,
    # whatever the order of the keys.
    for name in configurations:
        names_by_key = global_scoped_feature_registry[name].integrated_feature_names_by_key(
            configurations
        )
        for key, names in names_by_key.items():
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
                global_scoped_feature_registry=global_scoped_feature_registry,
            )
    return configurations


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

    The key `app` is required. A missing or null `features` or
    `configurations` gives none.

    Raises CommandError when `value` is not a valid flavor, or when the flavor
    enables a feature that does not allow the realm HOST to enable it.
    """
    with MappingReader(context=_flavor_context(name), value=value) as reader:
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
            configurations=reader.optional(
                key="configurations",
                parse=lambda item, *, context: _parse_configurations(
                    item,
                    context=context,
                    global_scoped_feature_registry=global_scoped_feature_registry,
                ),
                default=_NO_CONFIGURATIONS,
            ),
        )


def check_flavor_across_scopes(
    flavor: Flavor, *, name: str, global_scoped_feature_registry: GlobalScopedFeatureRegistry
) -> None:
    """Calls the check across the scopes of each feature that `flavor` configures.

    `name` is the name of the flavor. Each configuration of `flavor` must
    come from a feature in `global_scoped_feature_registry`. Raises
    CommandError when a check fails.
    """
    configurations_context = entry_context(context=_flavor_context(name), key="configurations")
    for feature_name, configuration in flavor.configurations.items():
        global_scoped_feature_registry[feature_name].check_across_scopes(
            context=entry_context(context=configurations_context, key=feature_name),
            flavor_configuration=configuration,
        )
