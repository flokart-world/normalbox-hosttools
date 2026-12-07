from ..features.claude import ClaudeFeature
from ..features.vscode.feature import VscodeIntegration


class ClaudeVscodeIntegration(VscodeIntegration):
    """The extension of Claude Code in VS Code."""

    source = ClaudeFeature.name
    extensions = ("Anthropic.claude-code",)
