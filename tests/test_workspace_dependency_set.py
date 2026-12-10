import tempfile
import unittest
from pathlib import Path

from normalbox.builtin_registry import BUILTIN_UNSCOPED_REGISTRY
from normalbox.errors import CommandError
from normalbox.features.base import UnscopedFeatureRegistry
from normalbox.features.git import GitImageLayer
from normalbox.integrations.claude_vscode import ClaudeVscodeIntegration
from normalbox.realm import Realm
from normalbox.trust import parse_trust
from normalbox.workspace_dependency_set import resolve_workspace_dependency_set
from tests.app_fixtures import FakeApp
from tests.feature_fixtures import BareUnscopedFeature, Plain
from tests.flavor_fixtures import VSCODE_ONLY_FLAVOR, make_flavor
from tests.trust_fixtures import scope_registry_globally
from tests.yaml_fixtures import yaml_document


class _App(BareUnscopedFeature):
    name = "app"
    allowed_initiators = frozenset({Realm.HOST})

    def app(self):
        return FakeApp()


class _HostOnly(BareUnscopedFeature):
    name = "host-only"
    allowed_initiators = frozenset({Realm.HOST})


_GLOBAL_SCOPED_WITH_REALMS = scope_registry_globally(
    UnscopedFeatureRegistry(feature_factories=[_App, _HostOnly, Plain], integrations=[])
)


def vscode_flavor(*, features=frozenset(), integrated_features=frozenset()):
    return make_flavor(
        app_name="vscode",
        features=features,
        configs={"vscode": {"features": sorted(integrated_features)}},
    )


class ResolveWorkspaceDependencySetTest(unittest.TestCase):
    def test_the_app_is_a_feature(self):
        flavor = VSCODE_ONLY_FLAVOR
        workspace_dependency_set = resolve_workspace_dependency_set(
            flavor=flavor,
            requested_names=(),
        )
        self.assertEqual(workspace_dependency_set.feature_names, frozenset({"vscode"}))
        self.assertEqual(workspace_dependency_set.integrations, ())

    def test_each_source_adds_its_features(self):
        cases = {
            "features of the flavor": (
                vscode_flavor(features=frozenset({"dind"})),
                (),
                {"vscode", "dind"},
            ),
            "features of the configuration of the app": (
                vscode_flavor(integrated_features=frozenset({"claude"})),
                (),
                {"vscode", "claude"},
            ),
            "features of config.yaml": (vscode_flavor(), ("dind",), {"vscode", "dind"}),
        }
        for label, (flavor, requested_names, expected) in cases.items():
            with self.subTest(label):
                workspace_dependency_set = resolve_workspace_dependency_set(
                    flavor=flavor,
                    requested_names=requested_names,
                )
                self.assertEqual(workspace_dependency_set.feature_names, frozenset(expected))

    def test_only_the_configuration_of_the_app_applies_integrations(self):
        cases = {
            "features of the flavor": (vscode_flavor(features=frozenset({"claude"})), ()),
            "features of config.yaml": (vscode_flavor(), ("claude",)),
        }
        for label, (flavor, requested_names) in cases.items():
            with self.subTest(label):
                workspace_dependency_set = resolve_workspace_dependency_set(
                    flavor=flavor,
                    requested_names=requested_names,
                )
                self.assertEqual(workspace_dependency_set.integrations, ())
        workspace_dependency_set = resolve_workspace_dependency_set(
            flavor=vscode_flavor(integrated_features=frozenset({"claude"})),
            requested_names=(),
        )
        self.assertEqual(
            [type(integration) for integration in workspace_dependency_set.integrations],
            [ClaudeVscodeIntegration],
        )

    def test_the_features_have_their_configurations_in_trust_yaml(self):
        trust = parse_trust(
            yaml_document({"configurations": {"git": {"system": {"user.name": "AI of Example"}}}}),
            unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
        )
        workspace_dependency_set = resolve_workspace_dependency_set(
            flavor=make_flavor(
                app_name="vscode",
                features=frozenset({"git"}),
                global_scoped_feature_registry=trust.global_scoped_feature_registry,
            ),
            requested_names=(),
        )
        (git_layer,) = [
            candidate
            for candidate in workspace_dependency_set.image_layers
            if isinstance(candidate, GitImageLayer)
        ]
        with tempfile.TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            git_layer.write_context(directory=directory)
            self.assertIn('name = "AI of Example"', (directory / "gitconfig").read_text())

    def test_rejects_a_requested_feature_that_the_guest_cannot_enable(self):
        cases = {
            "feature that the flavor does not enable": make_flavor(
                app_name="app", global_scoped_feature_registry=_GLOBAL_SCOPED_WITH_REALMS
            ),
            "feature that the flavor enables": make_flavor(
                app_name="app",
                features=frozenset({"host-only"}),
                global_scoped_feature_registry=_GLOBAL_SCOPED_WITH_REALMS,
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
                resolve_workspace_dependency_set(
                    flavor=flavor,
                    requested_names=("plain", "host-only"),
                )

    def test_rejects_a_requested_feature_that_is_not_in_the_registry(self):
        cases = {
            "unknown feature": ("gpu", "feature 'gpu' in features of config.yaml must be one of"),
            "feature in capitals": ("DIND", "feature 'DIND' in features of config.yaml"),
        }
        for label, (name, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                resolve_workspace_dependency_set(
                    flavor=VSCODE_ONLY_FLAVOR,
                    requested_names=(name,),
                )


if __name__ == "__main__":
    unittest.main()
