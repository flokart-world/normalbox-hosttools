"""Holds the features and the integration that the tests of the features share."""

from normalbox.features.base import Feature, FeatureFactory, FeatureRegistry, Integration
from normalbox.realms import Realm


class Plain(Feature):
    name = "plain"
    allowed_initiators = frozenset(Realm)


class Other(Feature):
    name = "other"
    allowed_initiators = frozenset(Realm)


class PlainOther(Integration):
    source = Plain.name
    target = Other.name


def create_feature(factory: FeatureFactory) -> Feature:
    """Returns the feature that `factory` creates in a registry of its own."""
    (feature,) = FeatureRegistry([factory], []).values()
    return feature
