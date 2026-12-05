from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from ..json_values import parse_json_object
from ..parsing import MappingReader
from .base import ConfigurationParser, Feature, FeatureRegistry


@dataclass(frozen=True)
class ClaudeConfiguration:
    # The settings of $CLAUDE_CONFIG_DIR/.claude.json.
    global_settings: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "global_settings", MappingProxyType(dict(self.global_settings)))


def _parse_configuration(
    context: str, value: object, feature_registry: FeatureRegistry
) -> ClaudeConfiguration:
    defaults = ClaudeConfiguration()
    with MappingReader(context, value) as reader:
        return ClaudeConfiguration(
            global_settings=reader.optional(
                "global", parse=parse_json_object, default=defaults.global_settings
            )
        )


# TODO: Install Claude Code in the layer of the host tools, and add the
# volume and the mounts of Claude Code. Until then, the feature has no effect.
class ClaudeFeature(Feature):
    """Claude Code."""

    name = "claude"

    def configuration_parser(self) -> ConfigurationParser:
        return _parse_configuration
