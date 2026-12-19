import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .errors import CommandError
from .feature_selection import (
    check_integrated_feature_names,
    check_realm_can_name,
    parse_feature_names,
)
from .features.base import FlavorScopedFeatureRegistry, GlobalScopedFeatureRegistry
from .parsing import MappingReader, check_mapping, entry_context
from .realm import Realm

DEFAULT_FLAVOR_NAME = "default"

_CONFIGURATIONS_KEY = "configurations"
_NO_FEATURES: frozenset[str] = frozenset()
_SHM_SIZE_RE = re.compile(r"(?P<count>[1-9][0-9]*)(?P<unit>[mg])")
_SHM_SIZE_UNITS = MappingProxyType({"m": 2**20, "g": 2**30})


@dataclass(frozen=True, kw_only=True)
class Flavor:
    app_name: str
    # The features that the flavor lists directly, not in the configuration
    # of another feature.
    features: frozenset[str] = _NO_FEATURES
    flavor_scoped_feature_registry: FlavorScopedFeatureRegistry
    # The size of /dev/shm of the box in bytes. None when the flavor does not
    # set it, so that the box gets the default size of the Docker daemon.
    shm_size: int | None = None


def _parse_app(
    value: object, *, context: str, global_scoped_feature_registry: GlobalScopedFeatureRegistry
) -> str:
    app_names = sorted(
        name
        for name in global_scoped_feature_registry
        if global_scoped_feature_registry.find_app(name) is not None
    )
    if not isinstance(value, str) or value not in app_names:
        raise CommandError(f"{context} must be one of: {', '.join(app_names)}")
    check_realm_can_name(
        Realm.HOST,
        context=context,
        names=(value,),
        scoped_feature_registry=global_scoped_feature_registry,
    )
    return value


def _parse_features(
    value: object, *, context: str, global_scoped_feature_registry: GlobalScopedFeatureRegistry
) -> frozenset[str]:
    names = parse_feature_names(
        value, context=context, global_scoped_feature_registry=global_scoped_feature_registry
    )
    check_realm_can_name(
        Realm.HOST,
        context=context,
        names=names,
        scoped_feature_registry=global_scoped_feature_registry,
    )
    return names


def _parse_shm_size(value: object, *, context: str) -> int:
    match = _SHM_SIZE_RE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise CommandError(
            f"{context} must be a positive integer with the unit m or g, such as 256m"
        )
    return int(match["count"]) * _SHM_SIZE_UNITS[match["unit"]]


def _scope_features_to_flavor(
    configs: Mapping[str, object],
    *,
    context: str,
    global_scoped_feature_registry: GlobalScopedFeatureRegistry,
) -> FlavorScopedFeatureRegistry:
    flavor_scoped_feature_registry = FlavorScopedFeatureRegistry(
        global_scoped_feature_registry=global_scoped_feature_registry,
        configs=configs,
        context=context,
    )
    for name, feature in flavor_scoped_feature_registry.items():
        for key, names in feature.integrated_feature_names_by_key().items():
            names_context = entry_context(context=entry_context(context=context, key=name), key=key)
            check_integrated_feature_names(
                names,
                context=names_context,
                target=name,
                global_scoped_feature_registry=global_scoped_feature_registry,
            )
            check_realm_can_name(
                Realm.HOST,
                context=names_context,
                names=names,
                scoped_feature_registry=global_scoped_feature_registry,
            )
    return flavor_scoped_feature_registry


def _flavor_context(name: str) -> str:
    return f"flavors.{name}"


def parse_flavor(
    value: object,
    *,
    name: str,
    global_scoped_feature_registry: GlobalScopedFeatureRegistry,
) -> Flavor:
    flavor_context = _flavor_context(name)
    with MappingReader(context=flavor_context, value=value) as reader:
        return Flavor(
            app_name=reader.required(
                key="app",
                parse=lambda item, *, context: _parse_app(
                    item,
                    context=context,
                    global_scoped_feature_registry=global_scoped_feature_registry,
                ),
            ),
            features=reader.optional(
                key="features",
                parse=lambda item, *, context: _parse_features(
                    item,
                    context=context,
                    global_scoped_feature_registry=global_scoped_feature_registry,
                ),
                default=_NO_FEATURES,
            ),
            flavor_scoped_feature_registry=_scope_features_to_flavor(
                reader.optional(key=_CONFIGURATIONS_KEY, parse=check_mapping, default={}),
                context=entry_context(context=flavor_context, key=_CONFIGURATIONS_KEY),
                global_scoped_feature_registry=global_scoped_feature_registry,
            ),
            shm_size=reader.optional(key="shm_size", parse=_parse_shm_size, default=None),
        )
