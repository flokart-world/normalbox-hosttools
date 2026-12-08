from ..features.claude import ClaudeUnscopedFeature
from ..features.vscode.feature import VscodeIntegration


class ClaudeVscodeIntegration(VscodeIntegration):
    source = ClaudeUnscopedFeature.name
    extensions = ("anthropic.claude-code",)
