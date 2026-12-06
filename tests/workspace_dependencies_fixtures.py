"""Holds the dependencies of a workspace that the tests of a run share."""

from normalbox.builtin_registry import BUILTIN_REGISTRY
from normalbox.features.base import DependencySet


# The dependencies of a workspace with VSCODE_ONLY_FLAVOR of grant_fixtures.
VSCODE_ONLY_DEPENDENCIES = DependencySet(
    registry=BUILTIN_REGISTRY, feature_names=frozenset({"vscode"})
)
DIND_DEPENDENCIES = DependencySet(
    registry=BUILTIN_REGISTRY, feature_names=frozenset({"vscode", "dind"})
)
CLAUDE_DEPENDENCIES = DependencySet(
    registry=BUILTIN_REGISTRY, feature_names=frozenset({"vscode", "claude"})
)
