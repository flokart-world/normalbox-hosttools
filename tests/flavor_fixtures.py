"""Holds the trust.yaml with flavors that the tests of flavors and of trust share."""

from normalbox.features.claude import ClaudeFlavorConfiguration
from normalbox.features.vscode.feature import VscodeFlavorConfiguration
from normalbox.flavors import Flavor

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

DEFAULT_FLAVOR = Flavor(
    app_name="vscode",
    features=frozenset({"dind"}),
    configurations={
        "vscode": VscodeFlavorConfiguration(
            features=frozenset({"claude"}), settings={"claudeCode.useTerminal": True}
        ),
        "claude": ClaudeFlavorConfiguration(global_settings={"leftArrowOpensAgents": False}),
    },
)
