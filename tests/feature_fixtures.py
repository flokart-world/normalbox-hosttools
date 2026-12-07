"""Holds the features and the integration that the tests of the features share."""

from normalbox.configuration_scope import ConfigurationScope, check_no_configuration
from normalbox.features.base import (
    FeatureFactory,
    FeatureRegistry,
    GlobalScopedFeature,
    Integration,
    UnscopedFeature,
)
from normalbox.realm import Realm


class BareUnscopedFeature(UnscopedFeature):
    """A feature that takes no configuration in the global scope, and adds nothing to a run.

    A subclass gives the name and the allowed initiators.
    """

    def scope_globally(self, *, config: object | None, context: str) -> GlobalScopedFeature:
        check_no_configuration(
            config, context=context, feature_name=self.name, scope=ConfigurationScope.GLOBAL
        )
        return GlobalScopedFeature(unscoped_feature=self)


class Plain(BareUnscopedFeature):
    name = "plain"
    allowed_initiators = frozenset(Realm)


class Other(BareUnscopedFeature):
    name = "other"
    allowed_initiators = frozenset(Realm)


class PlainOther(Integration):
    source = Plain.name
    target = Other.name


def create_feature(factory: FeatureFactory) -> UnscopedFeature:
    """Returns the feature that `factory` creates in a registry of its own."""
    (feature,) = FeatureRegistry(feature_factories=[factory], integrations=[]).values()
    return feature
