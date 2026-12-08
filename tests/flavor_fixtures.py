from collections.abc import Mapping

from normalbox.features.base import FlavorScopedFeatureRegistry, GlobalScopedFeatureRegistry
from normalbox.flavor import DEFAULT_FLAVOR_NAME, Flavor
from tests import TESTS_ROOT
from tests.trust_fixtures import BUILTIN_TRUST

BUILTIN_GLOBAL_SCOPED_REGISTRY = BUILTIN_TRUST.global_scoped_feature_registry

TRUST_YAML_WITH_FLAVORS = (TESTS_ROOT / "trust" / "with-flavors.yaml").read_bytes()


def scope_registry_to_flavor(
    global_scoped_feature_registry: GlobalScopedFeatureRegistry = BUILTIN_GLOBAL_SCOPED_REGISTRY,
    *,
    configs: Mapping[str, object] | None = None,
) -> FlavorScopedFeatureRegistry:
    return FlavorScopedFeatureRegistry(
        global_scoped_feature_registry=global_scoped_feature_registry,
        configs=configs or {},
        context=f"flavors.{DEFAULT_FLAVOR_NAME}.configurations",
    )


def make_flavor(
    *,
    app_name: str,
    features: frozenset[str] = frozenset(),
    configs: Mapping[str, object] | None = None,
    global_scoped_feature_registry: GlobalScopedFeatureRegistry = BUILTIN_GLOBAL_SCOPED_REGISTRY,
) -> Flavor:
    return Flavor(
        app_name=app_name,
        features=features,
        flavor_scoped_feature_registry=scope_registry_to_flavor(
            global_scoped_feature_registry, configs=configs
        ),
    )


VSCODE_ONLY_FLAVOR = make_flavor(app_name="vscode")

DEFAULT_FLAVOR = make_flavor(
    app_name="vscode",
    features=frozenset({"dind"}),
    configs={
        "vscode": {"features": ["claude"], "settings": {"claudeCode.useTerminal": True}},
        "claude": {"global": {"leftArrowOpensAgents": False}},
    },
)
