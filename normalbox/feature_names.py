"""Parses the names of features in the configuration files."""

from collections.abc import Iterable

from .errors import CommandError
from .features.base import FeatureRegistry
from .parsing import parse_unique_strings


def parse_unchecked_feature_names(context: str, value: object) -> frozenset[str]:
    """Returns the names of features in the list `value`, without a check against a registry.

    Raises CommandError unless `value` is a list of strings without a duplicate.
    """
    return frozenset(parse_unique_strings(context, value))


def check_feature_names(
    context: str, names: Iterable[str], *, feature_registry: FeatureRegistry
) -> None:
    """Raises CommandError unless each of `names` is the name of a feature in `feature_registry`.

    The error names the first of the sorted `names` that is not in the
    registry.
    """
    for name in sorted(names):
        if name not in feature_registry:
            values_text = ", ".join(sorted(feature_registry))
            raise CommandError(f"feature {name!r} in {context} must be one of: {values_text}")


def parse_feature_names(
    context: str, value: object, *, feature_registry: FeatureRegistry
) -> frozenset[str]:
    """Returns the names of features in the list `value`.

    Raises CommandError unless `value` is a list of names of features in
    `feature_registry`, without a duplicate.
    """
    names = parse_unchecked_feature_names(context, value)
    check_feature_names(context, names, feature_registry=feature_registry)
    return names


def parse_integrated_feature_names(
    context: str, value: object, *, target: str, feature_registry: FeatureRegistry
) -> frozenset[str]:
    """Returns the names of the features in the list `value` that integrate with `target`.

    Raises CommandError unless `value` is a list of names of features in
    `feature_registry` without a duplicate, and each of the features has an
    integration with the feature `target`.
    """
    names = parse_feature_names(context, value, feature_registry=feature_registry)
    unintegrated = feature_registry.find_name_without_integration(names, target=target)
    if unintegrated is not None:
        raise CommandError(
            f"feature {unintegrated!r} in {context} has no integration with feature {target}"
        )
    return names
