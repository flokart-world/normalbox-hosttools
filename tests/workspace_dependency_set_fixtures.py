"""Holds the dependency sets of workspaces that the tests of a run share."""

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
    """Returns the set of the features `feature_names` of `unscoped_feature_registry`.

    The set also has the integrations `integrations`. The features have
    their configurations in the global scope in `configs`, as
    scope_registry_globally gives them, and their configurations in the
    flavor in `flavor_configs`, as scope_registry_to_flavor gives them.
    """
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
    """Returns the dependency set of vscode and claude.

    `config_dir` is the config_dir of claude in the global scope.
    """
    return select_dependency_set(
        BUILTIN_UNSCOPED_REGISTRY,
        feature_names={"vscode", "claude"},
        configs={"claude": {"config_dir": str(config_dir)}},
    )


def dind_dependency_set(dind_root: Path) -> DependencySet:
    """Returns the dependency set of vscode and dind.

    The directory of the dind of each workspace is in `dind_root`.
    """
    return select_dependency_set(
        BUILTIN_UNSCOPED_REGISTRY,
        feature_names={"vscode", "dind"},
        configs={"dind": {"root": str(dind_root)}},
    )
