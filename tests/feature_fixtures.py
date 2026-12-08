from normalbox.configuration_scope import ConfigurationScope, check_no_configuration
from normalbox.features.base import (
    FeatureFactory,
    FlavorScopedFeature,
    GlobalScopedFeature,
    Integration,
    UnscopedFeature,
    UnscopedFeatureRegistry,
)
from normalbox.realm import Realm


class BareGlobalScopedFeature(GlobalScopedFeature):
    def scope_to_flavor(self, *, config: object, context: str) -> FlavorScopedFeature:
        check_no_configuration(
            config, context=context, feature_name=self.name, scope=ConfigurationScope.FLAVOR
        )
        return FlavorScopedFeature(global_scoped_feature=self)


class BareUnscopedFeature(UnscopedFeature):
    def scope_globally(self, *, config: object, context: str) -> GlobalScopedFeature:
        check_no_configuration(
            config, context=context, feature_name=self.name, scope=ConfigurationScope.GLOBAL
        )
        return BareGlobalScopedFeature(unscoped_feature=self)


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
    (feature,) = UnscopedFeatureRegistry(feature_factories=[factory], integrations=[]).values()
    return feature
