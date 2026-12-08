from enum import Enum

from .errors import CommandError


class ConfigurationScope(Enum):
    FLAVOR = "a flavor"
    GLOBAL = "the global scope"


def check_no_configuration(
    config: object, *, context: str, feature_name: str, scope: ConfigurationScope
) -> None:
    if config != {}:
        raise CommandError(
            f"{context} is not allowed, because feature {feature_name} has no settings in"
            f" {scope.value}"
        )
