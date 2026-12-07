"""Holds the flavors, and the trust.yaml with flavors, that the tests share."""

from collections.abc import Mapping

from normalbox.features.base import FlavorScopedFeatureRegistry, GlobalScopedFeatureRegistry
from normalbox.flavor import DEFAULT_FLAVOR_NAME, Flavor
from tests.trust_fixtures import BUILTIN_TRUST

BUILTIN_GLOBAL_SCOPED_REGISTRY = BUILTIN_TRUST.global_scoped_feature_registry

TRUST_YAML_WITH_FLAVORS = b"""\
flavors:
  default: &default
    app: vscode
    features: [dind]
    configurations: &default-configurations
      vscode: &default-vscode
        features: [claude]
        settings:
          "claudeCode.useTerminal": true
      claude:
        global:
          leftArrowOpensAgents: false
  rust:
    <<: *default
    configurations:
      <<: *default-configurations
      vscode:
        <<: *default-vscode
        extensions: [rust-lang.rust-analyzer]
workspaces:
  rx-devcontainer:
    path: /src/rx-devcontainer
    flavor: rust
  other:
    path: /src/other
"""


def scope_registry_to_flavor(
    global_scoped_feature_registry: GlobalScopedFeatureRegistry = BUILTIN_GLOBAL_SCOPED_REGISTRY,
    *,
    configs: Mapping[str, object] | None = None,
) -> FlavorScopedFeatureRegistry:
    """Returns each feature of `global_scoped_feature_registry` with its configuration in `configs`.

    `configs` maps the name of a feature to its configuration in the flavor
    DEFAULT_FLAVOR_NAME, as trust.yaml gives it. A feature without a
    configuration in `configs` gets an empty mapping.
    """
    return FlavorScopedFeatureRegistry(
        global_scoped_feature_registry=global_scoped_feature_registry,
        configs=configs or {},
        context=f"flavors.{DEFAULT_FLAVOR_NAME}.configurations",
    )


def make_flavor(
    *,
    app_name: str,
    features: frozenset[str] = frozenset(),
    configs: Mapping[str, object] | None = None,
    global_scoped_feature_registry: GlobalScopedFeatureRegistry = BUILTIN_GLOBAL_SCOPED_REGISTRY,
) -> Flavor:
    """Returns the flavor DEFAULT_FLAVOR_NAME of `app_name` and `features`, with `configs`.

    The features of the flavor have their configurations in `configs`, as
    scope_registry_to_flavor gives them.
    """
    return Flavor(
        app_name=app_name,
        features=features,
        flavor_scoped_feature_registry=scope_registry_to_flavor(
            global_scoped_feature_registry, configs=configs
        ),
    )


VSCODE_ONLY_FLAVOR = make_flavor(app_name="vscode")

DEFAULT_FLAVOR = make_flavor(
    app_name="vscode",
    features=frozenset({"dind"}),
    configs={
        "vscode": {"features": ["claude"], "settings": {"claudeCode.useTerminal": True}},
        "claude": {"global": {"leftArrowOpensAgents": False}},
    },
)
