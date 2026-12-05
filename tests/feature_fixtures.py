"""Holds the features and the integration that the tests of the features share."""

from normalbox.features.base import Feature, Integration


class Plain(Feature):
    name = "plain"


class Other(Feature):
    name = "other"


class PlainOther(Integration):
    source = Plain.name
    target = Other.name
