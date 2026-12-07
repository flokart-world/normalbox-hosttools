"""Parses and checks the features that the configuration files select by name."""

from collections.abc import Collection, Iterable

from .errors import CommandError
from .features.base import FlavorScopedFeatureRegistry, GlobalScopedFeatureRegistry
from .parsing import parse_unique_strings
from .realm import Realm

ScopedFeatureRegistry = GlobalScopedFeatureRegistry | FlavorScopedFeatureRegistry


def parse_unchecked_feature_names(value: object, *, context: str) -> frozenset[str]:
    """Returns the names of features in the list `value`, without a check against a registry.

    Raises CommandError unless `value` is a list of strings without a duplicate.
    """
    return frozenset(parse_unique_strings(value, context=context))


def check_feature_names(
    names: Iterable[str],
    *,
    context: str,
    scoped_feature_registry: ScopedFeatureRegistry,
) -> None:
    """Raises CommandError unless each of `names` is the name of a feature.

    The features are those of `scoped_feature_registry`.

    The error names the first of the sorted `names` that is not in the
    registry.
    """
    for name in sorted(names):
        if name not in scoped_feature_registry:
            values_text = ", ".join(sorted(scoped_feature_registry))
            raise CommandError(f"feature {name!r} in {context} must be one of: {values_text}")


def check_initiator(
    initiator: Realm,
    *,
    context: str,
    names: Iterable[str],
    scoped_feature_registry: ScopedFeatureRegistry,
) -> None:
    """Raises CommandError unless each feature of `names` allows `initiator` to enable it.

    Each of `names` must be the name of a feature in `scoped_feature_registry`.
    The error names the first of the sorted `names` that does not allow
    `initiator`.
    """
    for name in sorted(names):
        if initiator not in scoped_feature_registry[name].allowed_initiators:
            raise CommandError(
                f"feature {name!r} in {context} cannot be enabled by {initiator.value}"
            )


def parse_feature_names(
    value: object, *, context: str, global_scoped_feature_registry: GlobalScopedFeatureRegistry
) -> frozenset[str]:
    """Returns the names of features in the list `value`.

    Raises CommandError unless `value` is a list of names of features in
    `global_scoped_feature_registry`, without a duplicate.
    """
    names = parse_unchecked_feature_names(value, context=context)
    check_feature_names(
        names, context=context, scoped_feature_registry=global_scoped_feature_registry
    )
    return names


def check_integrated_feature_names(
    names: Collection[str],
    *,
    context: str,
    target: str,
    global_scoped_feature_registry: GlobalScopedFeatureRegistry,
) -> None:
    """Raises CommandError unless each of `names` integrates with the feature `target`.

    A name that is not in `global_scoped_feature_registry` also raises CommandError.
    """
    check_feature_names(
        names, context=context, scoped_feature_registry=global_scoped_feature_registry
    )
    unintegrated = global_scoped_feature_registry.find_name_without_integration(
        names=names, target=target
    )
    if unintegrated is not None:
        raise CommandError(
            f"feature {unintegrated!r} in {context} has no integration with feature {target}"
        )
