from ..features.claude import ClaudeUnscopedFeature
from ..features.vscode.feature import VscodeIntegration


class ClaudeVscodeIntegration(VscodeIntegration):
    """The extension of Claude Code in VS Code."""

    source = ClaudeUnscopedFeature.name
    extensions = ("anthropic.claude-code",)
