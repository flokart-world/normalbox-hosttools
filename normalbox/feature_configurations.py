"""Parses the configurations of features, by the name of the feature, in each scope."""

from enum import Enum
from typing import assert_never

from .errors import CommandError
from .features.base import ConfigurationParser, FeatureRegistry, UnscopedFeature
from .parsing import check_mapping, entry_context


class ConfigurationScope(Enum):
    """A scope of the configurations of features in `trust.yaml`."""

    FLAVOR = "a flavor"
    GLOBAL = "the global scope"

    def find_parser(self, feature: UnscopedFeature) -> ConfigurationParser | None:
        """Returns the parser of `feature` in this scope, or None when the feature takes none."""
        match self:
            case ConfigurationScope.FLAVOR:
                return feature.flavor_configuration_parser()
            case ConfigurationScope.GLOBAL:
                return feature.global_configuration_parser()
            case _:
                assert_never(self)


def parse_feature_configurations(
    value: object, *, context: str, feature_registry: FeatureRegistry, scope: ConfigurationScope
) -> dict[str, object]:
    """Returns the configurations in `scope` that the mapping `value` gives, by feature name.

    A key whose value is null gives no configuration. A key that is not the
    name of a feature in `feature_registry` is ignored. Raises CommandError
    when `value` is not a mapping, when a configuration is not valid, or
    when a feature takes no configuration in `scope`.
    """
    mapping = check_mapping(value, context=context)
    configurations = {}
    for name, item in mapping.items():
        # A person can remove a custom feature from the host and keep its
        # configurations, so that the feature can be added again later.
        if item is None or name not in feature_registry:
            continue
        configuration_context = entry_context(context=context, key=name)
        parse_configuration = scope.find_parser(feature_registry[name])
        if parse_configuration is None:
            raise CommandError(
                f"{configuration_context} is not allowed, because feature {name} has no"
                f" settings in {scope.value}"
            )
        configurations[name] = parse_configuration(item, context=configuration_context)
    return configurations
