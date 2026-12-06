"""Holds the dependencies of a workspace that the tests of a run share."""

from normalbox.features.base import DependencySet

# The dependencies of a workspace with VSCODE_ONLY_FLAVOR of grant_fixtures.
VSCODE_ONLY_DEPENDENCIES = DependencySet(feature_names=frozenset({"vscode"}))
DIND_DEPENDENCIES = DependencySet(feature_names=frozenset({"vscode", "dind"}))
