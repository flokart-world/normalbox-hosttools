import unittest

from normalbox.builtin_registry import BUILTIN_REGISTRY
from normalbox.errors import CommandError
from normalbox.features.base import (
    DependencySet,
    EnvEntry,
    Feature,
    FeatureRegistry,
)
from normalbox.features.claude import ClaudeFeature, ClaudeImageLayer
from normalbox.features.vscode.feature import VscodeApp, VscodeFeature
from normalbox.realm import Realm
from tests.feature_fixtures import Other, Plain, PlainOther, create_feature


class FeatureTest(unittest.TestCase):
    def test_a_feature_takes_no_integration_by_default(self):
        self.assertEqual(
            create_feature(Plain).integrated_feature_names_by_key({"plain": object()}), {}
        )

    def test_a_feature_must_define_its_allowed_initiators(self):
        class Unrealmed(Feature):
            name = "unrealmed"

        with self.assertRaisesRegex(TypeError, "allowed_initiators"):
            FeatureRegistry(feature_factories=[Unrealmed], integrations=[])

    def test_the_built_in_features_allow_their_realms(self):
        self.assertEqual(
            {name: feature.allowed_initiators for name, feature in BUILTIN_REGISTRY.items()},
            {
                "claude": {Realm.HOST, Realm.GUEST},
                "dind": {Realm.HOST, Realm.GUEST},
                "git": {Realm.HOST},
                "ssh": {Realm.HOST},
                "vscode": {Realm.HOST},
            },
        )

    def test_a_feature_has_no_part_by_default(self):
        plain = create_feature(Plain)
        self.assertIsNone(plain.flavor_configuration_parser())
        self.assertIsNone(plain.global_configuration_parser())
        self.assertIsNone(plain.image_layer())
        self.assertIsNone(plain.container_recipe())
        self.assertIsNone(plain.app())
        self.assertIsNone(plain.cleanup())

    def test_a_feature_checks_nothing_across_the_scopes_by_default(self):
        self.assertIsNone(
            create_feature(Plain).check_across_scopes(
                context="flavors.f", flavor_configuration=object(), global_configuration=None
            )
        )


class DependencySetTest(unittest.TestCase):
    def test_holds_the_features_in_the_order_of_their_names(self):
        registry = FeatureRegistry(feature_factories=[Plain, ClaudeFeature, Other], integrations=[])
        dependencies = DependencySet(
            registry=registry, feature_names=frozenset({"plain", "claude", "other"})
        )
        self.assertEqual(
            dependencies.features, (registry["claude"], registry["other"], registry["plain"])
        )

    def test_gives_the_layers_of_only_the_features_that_have_them(self):
        registry = FeatureRegistry(feature_factories=[Plain, ClaudeFeature], integrations=[])
        dependencies = DependencySet(
            registry=registry, feature_names=frozenset({"plain", "claude"})
        )
        self.assertEqual([type(layer) for layer in dependencies.image_layers], [ClaudeImageLayer])


class FeatureRegistryTest(unittest.TestCase):
    def setUp(self):
        self.integration = PlainOther()
        self.registry = FeatureRegistry(
            feature_factories=[Plain, Other], integrations=[self.integration]
        )

    def test_rejects_a_variable_that_another_feature_reserved(self):
        class Reserving(Feature):
            allowed_initiators = frozenset(Realm)

            def __init__(self, reservation, *, name):
                self._name = name
                reservation.reserve("SHARED_VAR")

            @property
            def name(self):
                return self._name

        with self.assertRaisesRegex(
            ValueError, "feature second reserves SHARED_VAR, which feature first reserved"
        ):
            FeatureRegistry(
                feature_factories=[lambda reservation: Reserving(reservation, name="first")]
                + [lambda reservation: Reserving(reservation, name="second")],
                integrations=[],
            )

    def test_the_ledger_gives_the_feature_and_the_name_of_each_handle(self):
        class Reserving(Feature):
            name = "reserving"
            allowed_initiators = frozenset(Realm)

            def __init__(self, reservation):
                self.handles = (reservation.reserve("A_VAR"), reservation.reserve("B_VAR"))

        registry = FeatureRegistry(feature_factories=[Reserving], integrations=[])
        a_handle, b_handle = registry["reserving"].handles
        self.assertEqual(
            dict(registry.env_ledger),
            {
                a_handle: EnvEntry(feature_name="reserving", env_name="A_VAR"),
                b_handle: EnvEntry(feature_name="reserving", env_name="B_VAR"),
            },
        )

    def test_reserves_the_env_names_of_the_features(self):
        self.assertEqual(dict(self.registry.env_ledger), {})
        self.assertEqual(
            [entry.env_name for entry in BUILTIN_REGISTRY.env_ledger.values()],
            [
                "NORMALBOX_VSCODE_EXTENSIONS",
                "NORMALBOX_VSCODE_COMMIT",
                "NORMALBOX_VSCODE_HARNESS_ID",
                "CLAUDE_CONFIG_DIR",
                "DOCKER_HOST",
                "SSH_AUTH_SOCK",
            ],
        )

    def test_finds_a_feature_by_its_name(self):
        self.assertIsInstance(self.registry["plain"], Plain)
        self.assertEqual(set(self.registry), {"plain", "other"})

    def test_finds_an_integration_by_its_source_and_target(self):
        self.assertIs(
            self.registry.find_integration(source="plain", target="other"), self.integration
        )
        self.assertIsNone(self.registry.find_integration(source="other", target="plain"))

    def test_finds_a_name_without_an_integration_with_a_target(self):
        self.assertIsNone(
            self.registry.find_name_without_integration(names=["plain"], target="other")
        )
        self.assertEqual(
            self.registry.find_name_without_integration(names=["plain", "other"], target="plain"),
            "other",
        )

    def test_finds_the_app_of_a_feature_by_its_name(self):
        registry = FeatureRegistry(feature_factories=[Plain, VscodeFeature], integrations=[])
        self.assertIsInstance(registry.find_app("vscode"), VscodeApp)
        self.assertIsNone(registry.find_app("plain"))
        self.assertIsNone(registry.find_app("absent"))

    def test_requires_the_app_of_a_feature_by_its_name(self):
        registry = FeatureRegistry(feature_factories=[Plain, VscodeFeature], integrations=[])
        self.assertIsInstance(registry.require_app("vscode"), VscodeApp)
        for name in ("plain", "absent"):
            with (
                self.subTest(name),
                self.assertRaisesRegex(
                    CommandError, f"^the host tools have no app of feature {name}$"
                ),
            ):
                registry.require_app(name)

    def test_rejects_an_integration_with_an_unknown_feature(self):
        with self.assertRaisesRegex(ValueError, "names the unknown feature other"):
            FeatureRegistry(feature_factories=[Plain], integrations=[self.integration])


if __name__ == "__main__":
    unittest.main()
