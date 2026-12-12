from collections.abc import Collection, Iterable, Mapping, Sequence

from .errors import CommandError
from .features.base import (
    FlavorScopedFeatureRegistry,
    GlobalScopedFeatureRegistry,
    NameEffect,
)
from .parsing import parse_unique_strings
from .realm import Realm
from .terminal_text import quote_untrusted_text

ScopedFeatureRegistry = GlobalScopedFeatureRegistry | FlavorScopedFeatureRegistry


def parse_unchecked_feature_names(value: object, *, context: str) -> frozenset[str]:
    return frozenset(parse_unique_strings(value, context=context))


def check_feature_names(
    names: Iterable[str],
    *,
    context: str,
    scoped_feature_registry: ScopedFeatureRegistry,
) -> None:
    for name in sorted(names):
        if name not in scoped_feature_registry:
            values_text = ", ".join(sorted(scoped_feature_registry))
            raise CommandError(
                f"feature {quote_untrusted_text(name)} in {context} must be one of: {values_text}"
            )


def check_realm_can_name(
    realm: Realm,
    *,
    context: str,
    names: Iterable[str],
    scoped_feature_registry: ScopedFeatureRegistry,
) -> None:
    """Raises CommandError when the settings of `realm` cannot name a feature of `names`."""
    for name in sorted(names):
        if realm not in scoped_feature_registry[name].name_effects_by_realm:
            raise CommandError(f"feature {name!r} in {context} cannot be enabled by {realm.value}")


def find_requests_without_enabler(
    names_by_realm: Mapping[Realm, Collection[str]],
    *,
    scoped_feature_registry: ScopedFeatureRegistry,
) -> Mapping[Realm, Sequence[str]]:
    """Returns the features that a realm only requests and that no realm enables.

    `names_by_realm` gives the features that the settings of each realm
    name. The result has only the realms with such a feature.
    """

    def names_with_effect(realm: Realm, effect: NameEffect) -> frozenset[str]:
        return frozenset(
            name
            for name in names_by_realm[realm]
            if scoped_feature_registry[name].name_effects_by_realm.get(realm) is effect
        )

    enabled = frozenset[str]().union(
        *(names_with_effect(realm, NameEffect.ENABLES) for realm in names_by_realm)
    )
    requests = {
        realm: sorted(names_with_effect(realm, NameEffect.REQUESTS) - enabled)
        for realm in names_by_realm
    }
    return {realm: names for realm, names in requests.items() if names}


def parse_feature_names(
    value: object, *, context: str, global_scoped_feature_registry: GlobalScopedFeatureRegistry
) -> frozenset[str]:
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
