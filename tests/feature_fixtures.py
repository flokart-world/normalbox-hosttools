"""Holds the features and the integration that the tests of the features share."""

from normalbox.features.base import Feature, FeatureFactory, FeatureRegistry, Integration


class Plain(Feature):
    name = "plain"


class Other(Feature):
    name = "other"


class PlainOther(Integration):
    source = Plain.name
    target = Other.name


def create_feature(factory: FeatureFactory) -> Feature:
    """Returns the feature that `factory` creates in a registry of its own."""
    (feature,) = FeatureRegistry([factory], []).values()
    return feature
