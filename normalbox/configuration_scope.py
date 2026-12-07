"""Defines the scopes of the configurations of features in trust.yaml.

The module also defines the check that raises an error when a feature gets a
configuration in a scope where the feature takes no configuration.
"""

from enum import Enum

from .errors import CommandError


class ConfigurationScope(Enum):
    """A scope of the configurations of features in `trust.yaml`."""

    FLAVOR = "a flavor"
    GLOBAL = "the global scope"


def check_no_configuration(
    config: object | None, *, context: str, feature_name: str, scope: ConfigurationScope
) -> None:
    """Raises CommandError when `config` is not None.

    `config` is the configuration that the feature `feature_name` gets in
    `scope`, at the place `context`. The error states that the feature takes
    no configuration in `scope`.
    """
    if config is not None:
        raise CommandError(
            f"{context} is not allowed, because feature {feature_name} has no settings in"
            f" {scope.value}"
        )
