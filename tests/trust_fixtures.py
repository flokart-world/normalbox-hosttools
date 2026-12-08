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
    return GlobalScopedFeatureRegistry(
        unscoped_feature_registry=unscoped_feature_registry,
        configs=configs or {},
        context="configurations",
    )


def scope_builtin_feature_globally(name: str, *, config: object) -> GlobalScopedFeature:
    return BUILTIN_UNSCOPED_REGISTRY[name].scope_globally(
        config=config, context=f"configurations.{name}"
    )


BUILTIN_TRUST = Trust(
    global_scoped_feature_registry=scope_registry_globally(BUILTIN_UNSCOPED_REGISTRY)
)


def make_trust(**fields) -> Trust:
    return Trust(
        global_scoped_feature_registry=BUILTIN_TRUST.global_scoped_feature_registry, **fields
    )
