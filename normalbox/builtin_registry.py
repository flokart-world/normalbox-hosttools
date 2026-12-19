from .features.base import UnscopedFeatureRegistry
from .features.claude import ClaudeUnscopedFeature
from .features.dind import DindUnscopedFeature
from .features.git import GitUnscopedFeature
from .features.gpu import GpuUnscopedFeature
from .features.ssh import SshUnscopedFeature
from .features.vscode.feature import VscodeUnscopedFeature
from .integrations.claude_vscode import ClaudeVscodeIntegration

BUILTIN_UNSCOPED_REGISTRY = UnscopedFeatureRegistry(
    feature_factories=[
        VscodeUnscopedFeature,
        ClaudeUnscopedFeature,
        DindUnscopedFeature,
        SshUnscopedFeature,
        GitUnscopedFeature,
        GpuUnscopedFeature,
    ],
    integrations=[ClaudeVscodeIntegration()],
)
