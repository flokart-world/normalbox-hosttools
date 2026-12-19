import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType

from normalbox.builtin_registry import BUILTIN_UNSCOPED_REGISTRY
from normalbox.errors import CommandError
from normalbox.features.base import NameEffect, UnscopedFeatureRegistry
from normalbox.features.git import GitImageLayer
from normalbox.integrations.claude_vscode import ClaudeVscodeIntegration
from normalbox.realm import Realm
from normalbox.trust import parse_trust
from normalbox.workspace_dependency_set import resolve_workspace_dependency_set
from tests.app_fixtures import FakeApp
from tests.feature_fixtures import BareUnscopedFeature, GuestRequests, HostOnly, Plain
from tests.flavor_fixtures import VSCODE_ONLY_FLAVOR, make_flavor
from tests.trust_fixtures import scope_registry_globally
from tests.yaml_fixtures import yaml_document


class _App(BareUnscopedFeature):
    name = "app"
    name_effects_by_realm = MappingProxyType({Realm.HOST: NameEffect.ENABLES})

    def app(self):
        return FakeApp()


class _HostRequests(BareUnscopedFeature):
    name = "host-requests"
    name_effects_by_realm = MappingProxyType(
        {Realm.HOST: NameEffect.REQUESTS, Realm.GUEST: NameEffect.ENABLES}
    )


class _OnlyRequested(BareUnscopedFeature):
    name = "only-requested"
    name_effects_by_realm = MappingProxyType(dict.fromkeys(Realm, NameEffect.REQUESTS))


_GLOBAL_SCOPED_WITH_REALMS = scope_registry_globally(
    UnscopedFeatureRegistry(
        feature_factories=[
            _App,
            HostOnly,
            GuestRequests,
            _HostRequests,
            _OnlyRequested,
            Plain,
        ],
        integrations=[],
    )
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
            "features of config.yaml": (vscode_flavor(), ("claude",), {"vscode", "claude"}),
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

    def test_accepts_a_request_of_the_guest_for_a_feature_that_the_flavor_lists(self):
        workspace_dependency_set = resolve_workspace_dependency_set(
            flavor=make_flavor(
                app_name="app",
                features=frozenset({"guest-requests"}),
                global_scoped_feature_registry=_GLOBAL_SCOPED_WITH_REALMS,
            ),
            requested_names=("guest-requests",),
        )
        self.assertEqual(
            workspace_dependency_set.feature_names, frozenset({"app", "guest-requests"})
        )

    def test_rejects_a_request_of_the_guest_for_a_feature_that_trust_yaml_does_not_enable(self):
        with self.assertRaisesRegex(
            CommandError,
            "^config.yaml requests features that trust.yaml does not enable: guest-requests$",
        ):
            resolve_workspace_dependency_set(
                flavor=make_flavor(
                    app_name="app", global_scoped_feature_registry=_GLOBAL_SCOPED_WITH_REALMS
                ),
                requested_names=("plain", "guest-requests"),
            )

    def test_accepts_a_request_of_the_host_for_a_feature_that_the_guest_enables(self):
        workspace_dependency_set = resolve_workspace_dependency_set(
            flavor=make_flavor(
                app_name="app",
                features=frozenset({"host-requests"}),
                global_scoped_feature_registry=_GLOBAL_SCOPED_WITH_REALMS,
            ),
            requested_names=("host-requests",),
        )
        self.assertEqual(
            workspace_dependency_set.feature_names, frozenset({"app", "host-requests"})
        )

    def test_rejects_a_request_of_the_host_for_a_feature_that_the_guest_does_not_name(self):
        with self.assertRaisesRegex(
            CommandError,
            "^trust.yaml requests features that config.yaml does not enable: host-requests$",
        ):
            resolve_workspace_dependency_set(
                flavor=make_flavor(
                    app_name="app",
                    features=frozenset({"host-requests"}),
                    global_scoped_feature_registry=_GLOBAL_SCOPED_WITH_REALMS,
                ),
                requested_names=("plain",),
            )

    def test_rejects_a_feature_that_each_realm_only_requests(self):
        with self.assertRaisesRegex(
            CommandError,
            "^trust.yaml requests features that config.yaml does not"
            " enable: only-requested. config.yaml requests features that trust.yaml"
            " does not enable: only-requested$",
        ):
            resolve_workspace_dependency_set(
                flavor=make_flavor(
                    app_name="app",
                    features=frozenset({"only-requested"}),
                    global_scoped_feature_registry=_GLOBAL_SCOPED_WITH_REALMS,
                ),
                requested_names=("only-requested",),
            )

    def test_rejects_a_requested_feature_that_is_not_in_the_registry(self):
        cases = {
            "unknown feature": (
                "unknown",
                "feature 'unknown' in features of config.yaml must be one of",
            ),
            "feature in capitals": ("DIND", "feature 'DIND' in features of config.yaml"),
            "long name": (
                "x" * 2000,
                "^feature 'x{1000}' and 1000 more character\\(s\\) in features of config.yaml",
            ),
        }
        for label, (name, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                resolve_workspace_dependency_set(
                    flavor=VSCODE_ONLY_FLAVOR,
                    requested_names=(name,),
                )


if __name__ == "__main__":
    unittest.main()
