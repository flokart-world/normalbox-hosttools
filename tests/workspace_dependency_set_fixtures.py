"""Holds the dependency sets of workspaces that the tests of a run share."""

from normalbox.builtin_registry import BUILTIN_REGISTRY

# The dependency set of a workspace with VSCODE_ONLY_FLAVOR of grant_fixtures.
VSCODE_ONLY_DEPENDENCY_SET = BUILTIN_REGISTRY.select({"vscode"})
DIND_DEPENDENCY_SET = BUILTIN_REGISTRY.select({"vscode", "dind"})
CLAUDE_DEPENDENCY_SET = BUILTIN_REGISTRY.select({"vscode", "claude"})
