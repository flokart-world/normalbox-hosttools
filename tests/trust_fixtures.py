"""Holds the trusts and the global scopes of features that the tests share."""

from collections.abc import Mapping

from normalbox.builtin_registry import BUILTIN_UNSCOPED_REGISTRY
from normalbox.features.base import (
    GlobalScopedFeature,
    GlobalScopedFeatureRegistry,
    UnscopedFeatureRegistry,
)
from normalbox.trust import Trust


def scope_registry_globally(
    unscoped_feature_registry: UnscopedFeatureRegistry,
    *,
    configs: Mapping[str, object] | None = None,
) -> GlobalScopedFeatureRegistry:
    """Returns each feature of `unscoped_feature_registry` with its configuration in `configs`.

    `configs` maps the name of a feature to its configuration in the global
    scope, as trust.yaml gives it. A feature without a configuration in
    `configs` gets none.
    """
    return GlobalScopedFeatureRegistry(
        unscoped_feature_registry=unscoped_feature_registry,
        configs=configs or {},
        context="configurations",
    )


def scope_builtin_feature_globally(name: str, *, config: object) -> GlobalScopedFeature:
    """Returns the built-in feature `name` with `config`, its configuration in the global scope.

    `config` is the value that trust.yaml gives at configurations.`name`.
    """
    return BUILTIN_UNSCOPED_REGISTRY[name].scope_globally(
        config=config, context=f"configurations.{name}"
    )


BUILTIN_TRUST = Trust(
    global_scoped_feature_registry=scope_registry_globally(BUILTIN_UNSCOPED_REGISTRY)
)


def make_trust(**fields) -> Trust:
    """Returns the trust with `fields` and with the global scoped features of BUILTIN_TRUST."""
    return Trust(
        global_scoped_feature_registry=BUILTIN_TRUST.global_scoped_feature_registry, **fields
    )
