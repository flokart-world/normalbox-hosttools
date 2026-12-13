from types import MappingProxyType

from normalbox.configuration_scope import ConfigurationScope, check_no_configuration
from normalbox.features.base import (
    FeatureFactory,
    FlavorScopedFeature,
    GlobalScopedFeature,
    Integration,
    NameEffect,
    UnscopedFeature,
    UnscopedFeatureRegistry,
)
from normalbox.realm import Realm


class BareGlobalScopedFeature(GlobalScopedFeature):
    def paths_that_no_workspace_may_overlap(self):
        return ()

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
    name_effects_by_realm = MappingProxyType(dict.fromkeys(Realm, NameEffect.ENABLES))


class Other(BareUnscopedFeature):
    name = "other"
    name_effects_by_realm = MappingProxyType(dict.fromkeys(Realm, NameEffect.ENABLES))


class HostOnly(BareUnscopedFeature):
    name = "host-only"
    name_effects_by_realm = MappingProxyType({Realm.HOST: NameEffect.ENABLES})


class GuestRequests(BareUnscopedFeature):
    name = "guest-requests"
    name_effects_by_realm = MappingProxyType(
        {Realm.HOST: NameEffect.ENABLES, Realm.GUEST: NameEffect.REQUESTS}
    )


class PlainOther(Integration):
    source = Plain.name
    target = Other.name


def create_feature(factory: FeatureFactory) -> UnscopedFeature:
    (feature,) = UnscopedFeatureRegistry(feature_factories=[factory], integrations=[]).values()
    return feature
