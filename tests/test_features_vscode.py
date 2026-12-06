import unittest

from normalbox.features.claude import ClaudeConfiguration
from normalbox.features.vscode import VscodeConfiguration, find_vscode_configuration


class FindVscodeConfigurationTest(unittest.TestCase):
    def test_returns_the_configuration_of_vscode(self):
        vscode = VscodeConfiguration(settings={"editor.fontSize": 14})
        configurations = {"vscode": vscode, "claude": ClaudeConfiguration()}
        self.assertIs(find_vscode_configuration(configurations), vscode)

    def test_returns_the_default_configuration_without_one_of_vscode(self):
        configurations = {"claude": ClaudeConfiguration()}
        self.assertEqual(find_vscode_configuration(configurations), VscodeConfiguration())


if __name__ == "__main__":
    unittest.main()
