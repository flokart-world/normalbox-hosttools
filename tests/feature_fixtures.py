"""Holds the features and the integration that the tests of the features share."""

from normalbox.features.base import FeatureFactory, FeatureRegistry, Integration, UnscopedFeature
from normalbox.realm import Realm


class Plain(UnscopedFeature):
    name = "plain"
    allowed_initiators = frozenset(Realm)


class Other(UnscopedFeature):
    name = "other"
    allowed_initiators = frozenset(Realm)


class PlainOther(Integration):
    source = Plain.name
    target = Other.name


def create_feature(factory: FeatureFactory) -> UnscopedFeature:
    """Returns the feature that `factory` creates in a registry of its own."""
    (feature,) = FeatureRegistry(feature_factories=[factory], integrations=[]).values()
    return feature
