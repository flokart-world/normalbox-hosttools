import unittest

from normalbox.builtin_registry import BUILTIN_REGISTRY
from normalbox.features.claude import ClaudeConfiguration
from normalbox.features.vscode import (
    VscodeConfiguration,
    VscodeIntegration,
    collect_vscode_extensions,
    find_vscode_configuration,
)
from tests.feature_fixtures import PlainOther


class FirstVscodeIntegration(VscodeIntegration):
    source = "first"
    extensions = ("first.one", "shared.one")


class SecondVscodeIntegration(VscodeIntegration):
    source = "second"
    extensions = ("second.one",)


class FindVscodeConfigurationTest(unittest.TestCase):
    def test_returns_the_configuration_of_vscode(self):
        vscode = VscodeConfiguration(settings={"editor.fontSize": 14})
        configurations = {"vscode": vscode, "claude": ClaudeConfiguration()}
        self.assertIs(find_vscode_configuration(configurations), vscode)

    def test_returns_the_default_configuration_without_one_of_vscode(self):
        configurations = {"claude": ClaudeConfiguration()}
        self.assertEqual(find_vscode_configuration(configurations), VscodeConfiguration())


class VscodeFeatureTest(unittest.TestCase):
    def test_integrated_features_come_from_the_configuration_of_vscode(self):
        configurations = {"vscode": VscodeConfiguration(features=frozenset({"claude"}))}
        self.assertEqual(
            BUILTIN_REGISTRY["vscode"].integrated_feature_names_by_key(configurations),
            {"features": frozenset({"claude"})},
        )
        self.assertEqual(
            BUILTIN_REGISTRY["vscode"].integrated_feature_names_by_key({}),
            {"features": frozenset()},
        )


class CollectVscodeExtensionsTest(unittest.TestCase):
    def test_lists_the_extensions_of_the_integrations_and_then_of_the_configuration(self):
        configurations = {
            "vscode": VscodeConfiguration(extensions=("configured.one", "shared.one"))
        }
        self.assertEqual(
            collect_vscode_extensions(
                [FirstVscodeIntegration(), SecondVscodeIntegration()], configurations
            ),
            ("first.one", "shared.one", "second.one", "configured.one", "shared.one"),
        )

    def test_ignores_an_integration_with_another_feature(self):
        self.assertEqual(collect_vscode_extensions([PlainOther()], {}), ())


if __name__ == "__main__":
    unittest.main()
