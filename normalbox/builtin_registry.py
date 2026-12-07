"""Holds the features and the integrations that normalbox provides."""

from .features.base import FeatureRegistry
from .features.claude import ClaudeFeature
from .features.dind import DindFeature
from .features.git import GitFeature
from .features.ssh import SshFeature
from .features.vscode.feature import VscodeFeature
from .integrations.claude_vscode import ClaudeVscodeIntegration

BUILTIN_REGISTRY = FeatureRegistry(
    feature_factories=[VscodeFeature, ClaudeFeature, DindFeature, SshFeature, GitFeature],
    integrations=[ClaudeVscodeIntegration()],
)
