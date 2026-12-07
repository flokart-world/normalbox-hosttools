import unittest

from normalbox.builtin_registry import BUILTIN_REGISTRY
from normalbox.errors import CommandError
from normalbox.features.base import Feature, FeatureRegistry
from normalbox.features.vscode.feature import VscodeFlavorConfiguration
from normalbox.flavor import Flavor
from normalbox.integrations.claude_vscode import ClaudeVscodeIntegration
from normalbox.realm import Realm
from normalbox.workspace_dependencies import resolve_dependencies
from tests.app_fixtures import FakeApp
from tests.feature_fixtures import Plain


class _App(Feature):
    name = "app"
    allowed_initiators = frozenset({Realm.HOST})

    def app(self):
        return FakeApp()


class _HostOnly(Feature):
    name = "host-only"
    allowed_initiators = frozenset({Realm.HOST})


_REGISTRY_WITH_REALMS = FeatureRegistry(feature_factories=[_App, _HostOnly, Plain], integrations=[])


def vscode_flavor(*, features=frozenset(), integrated=frozenset()):
    return Flavor(
        app_name="vscode",
        features=features,
        configurations={"vscode": VscodeFlavorConfiguration(features=integrated)},
    )


class ResolveDependenciesTest(unittest.TestCase):
    def test_holds_the_registry_with_its_whole_ledger(self):
        # The run has no claude, but the name of claude is reserved too.
        dependencies = resolve_dependencies(
            flavor=vscode_flavor(), requested_names=(), feature_registry=BUILTIN_REGISTRY
        )
        self.assertIs(dependencies.registry, BUILTIN_REGISTRY)

    def test_the_app_is_a_feature(self):
        flavor = Flavor(app_name="vscode")
        workspace_dependencies = resolve_dependencies(
            flavor=flavor, requested_names=(), feature_registry=BUILTIN_REGISTRY
        )
        self.assertEqual(workspace_dependencies.feature_names, frozenset({"vscode"}))
        self.assertEqual(workspace_dependencies.integrations, ())

    def test_each_source_adds_its_features(self):
        cases = {
            "features of the flavor": (
                vscode_flavor(features=frozenset({"dind"})),
                (),
                {"vscode", "dind"},
            ),
            "features of the configuration of the app": (
                vscode_flavor(integrated=frozenset({"claude"})),
                (),
                {"vscode", "claude"},
            ),
            "features of config.yaml": (vscode_flavor(), ("dind",), {"vscode", "dind"}),
        }
        for label, (flavor, requested_names, expected) in cases.items():
            with self.subTest(label):
                workspace_dependencies = resolve_dependencies(
                    flavor=flavor,
                    requested_names=requested_names,
                    feature_registry=BUILTIN_REGISTRY,
                )
                self.assertEqual(workspace_dependencies.feature_names, frozenset(expected))

    def test_only_the_configuration_of_the_app_applies_integrations(self):
        cases = {
            "features of the flavor": (vscode_flavor(features=frozenset({"claude"})), ()),
            "features of config.yaml": (vscode_flavor(), ("claude",)),
        }
        for label, (flavor, requested_names) in cases.items():
            with self.subTest(label):
                workspace_dependencies = resolve_dependencies(
                    flavor=flavor,
                    requested_names=requested_names,
                    feature_registry=BUILTIN_REGISTRY,
                )
                self.assertEqual(workspace_dependencies.integrations, ())
        workspace_dependencies = resolve_dependencies(
            flavor=vscode_flavor(integrated=frozenset({"claude"})),
            requested_names=(),
            feature_registry=BUILTIN_REGISTRY,
        )
        self.assertEqual(
            [type(integration) for integration in workspace_dependencies.integrations],
            [ClaudeVscodeIntegration],
        )

    def test_rejects_a_requested_feature_that_the_guest_cannot_enable(self):
        cases = {
            "feature that the flavor does not enable": Flavor(app_name="app"),
            "feature that the flavor enables": Flavor(
                app_name="app", features=frozenset({"host-only"})
            ),
        }
        for label, flavor in cases.items():
            with (
                self.subTest(label),
                self.assertRaisesRegex(
                    CommandError,
                    "feature 'host-only' in features of config.yaml cannot be enabled by the guest",
                ),
            ):
                resolve_dependencies(
                    flavor=flavor,
                    requested_names=("plain", "host-only"),
                    feature_registry=_REGISTRY_WITH_REALMS,
                )

    def test_rejects_a_requested_feature_that_is_not_in_the_registry(self):
        cases = {
            "unknown feature": ("gpu", "feature 'gpu' in features of config.yaml must be one of"),
            "feature in capitals": ("DIND", "feature 'DIND' in features of config.yaml"),
        }
        for label, (name, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                resolve_dependencies(
                    flavor=Flavor(app_name="vscode"),
                    requested_names=(name,),
                    feature_registry=BUILTIN_REGISTRY,
                )


if __name__ == "__main__":
    unittest.main()
