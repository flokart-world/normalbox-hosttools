from collections.abc import Iterable, Mapping
from pathlib import Path

from normalbox.builtin_registry import BUILTIN_UNSCOPED_REGISTRY
from normalbox.features.base import DependencySet, Integration, UnscopedFeatureRegistry
from tests.flavor_fixtures import scope_registry_to_flavor
from tests.trust_fixtures import scope_registry_globally


def select_dependency_set(
    unscoped_feature_registry: UnscopedFeatureRegistry,
    *,
    feature_names: Iterable[str],
    configs: Mapping[str, object] | None = None,
    flavor_configs: Mapping[str, object] | None = None,
    integrations: Iterable[Integration] = (),
) -> DependencySet:
    return scope_registry_to_flavor(
        scope_registry_globally(unscoped_feature_registry, configs=configs), configs=flavor_configs
    ).select(feature_names, integrations=integrations)


# The dependency set of a workspace with VSCODE_ONLY_FLAVOR of flavor_fixtures.
VSCODE_ONLY_DEPENDENCY_SET = select_dependency_set(
    BUILTIN_UNSCOPED_REGISTRY, feature_names={"vscode"}
)
CLAUDE_DEPENDENCY_SET = select_dependency_set(
    BUILTIN_UNSCOPED_REGISTRY, feature_names={"vscode", "claude"}
)


def claude_dependency_set(config_dir: Path) -> DependencySet:
    return select_dependency_set(
        BUILTIN_UNSCOPED_REGISTRY,
        feature_names={"vscode", "claude"},
        configs={"claude": {"config_dir": str(config_dir)}},
    )


DIND_RUN_COMMAND = ("dind-control", "run")


def dind_config(dind_root: Path) -> dict[str, object]:
    return {"root": str(dind_root), "run": list(DIND_RUN_COMMAND)}


def dind_dependency_set(dind_root: Path) -> DependencySet:
    return select_dependency_set(
        BUILTIN_UNSCOPED_REGISTRY,
        feature_names={"vscode", "dind"},
        configs={"dind": dind_config(dind_root)},
    )
