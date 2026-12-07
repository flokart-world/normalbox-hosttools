import unittest

from normalbox.builtin_registry import BUILTIN_REGISTRY
from normalbox.errors import CommandError
from normalbox.features.base import (
    DependencySet,
    EnvEntry,
    FeatureRegistry,
)
from normalbox.features.claude import ClaudeImageLayer, ClaudeUnscopedFeature
from normalbox.features.vscode.feature import VscodeApp, VscodeUnscopedFeature
from normalbox.realm import Realm
from tests.feature_fixtures import (
    BareUnscopedFeature,
    Other,
    Plain,
    PlainOther,
    create_feature,
)
from tests.trust_fixtures import scope_registry_globally


def _scope_plain_globally():
    return create_feature(Plain).scope_globally(config=None, context="configurations.plain")


class FeatureTest(unittest.TestCase):
    def test_a_feature_takes_no_integration_by_default(self):
        self.assertEqual(
            _scope_plain_globally().integrated_feature_names_by_key({"plain": object()}), {}
        )

    def test_a_feature_must_define_its_allowed_initiators(self):
        class Unrealmed(BareUnscopedFeature):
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
        self.assertIsNone(create_feature(Plain).app())
        plain = _scope_plain_globally()
        self.assertIsNone(plain.flavor_configuration_parser())
        self.assertIsNone(plain.image_layer())
        self.assertIsNone(plain.container_recipe())
        self.assertIsNone(plain.cleanup())

    def test_a_feature_checks_nothing_across_the_scopes_by_default(self):
        self.assertIsNone(
            _scope_plain_globally().check_across_scopes(
                context="flavors.f", flavor_configuration=object()
            )
        )


class DependencySetTest(unittest.TestCase):
    def setUp(self):
        self.features = scope_registry_globally(
            FeatureRegistry(
                feature_factories=[Plain, ClaudeUnscopedFeature, Other], integrations=[]
            )
        )

    def test_sorts_the_features_that_it_is_created_with(self):
        features = self.features
        dependency_set = DependencySet(
            features=(features["plain"], features["claude"], features["other"])
        )
        self.assertEqual(
            dependency_set.features, (features["claude"], features["other"], features["plain"])
        )

    def test_rejects_2_features_of_the_same_name(self):
        with self.assertRaisesRegex(ValueError, "2 features of the same name"):
            DependencySet(features=(self.features["plain"], _scope_plain_globally()))

    def test_gives_the_layers_of_only_the_features_that_have_them(self):
        dependency_set = DependencySet(features=(self.features["plain"], self.features["claude"]))
        self.assertEqual([type(layer) for layer in dependency_set.image_layers], [ClaudeImageLayer])


class GlobalScopedFeatureRegistryTest(unittest.TestCase):
    def setUp(self):
        self.registry = FeatureRegistry(feature_factories=[Plain, Other], integrations=[])

    def test_the_scope_gives_each_feature_of_the_registry(self):
        global_scoped = scope_registry_globally(self.registry)
        self.assertEqual(set(global_scoped), {"plain", "other"})

    def test_select_rejects_a_name_outside_the_registry(self):
        with self.assertRaises(KeyError):
            scope_registry_globally(self.registry).select({"plain", "gpu"})

    def test_finds_the_app_of_a_feature_by_its_name(self):
        registry = scope_registry_globally(
            FeatureRegistry(feature_factories=[Plain, VscodeUnscopedFeature], integrations=[])
        )
        self.assertIsInstance(registry.find_app("vscode"), VscodeApp)
        self.assertIsNone(registry.find_app("plain"))
        self.assertIsNone(registry.find_app("absent"))

    def test_requires_the_app_of_a_feature_by_its_name(self):
        registry = scope_registry_globally(
            FeatureRegistry(feature_factories=[Plain, VscodeUnscopedFeature], integrations=[])
        )
        self.assertIsInstance(registry.require_app("vscode"), VscodeApp)
        for name in ("plain", "absent"):
            with (
                self.subTest(name),
                self.assertRaisesRegex(
                    CommandError, f"^the host tools have no app of feature {name}$"
                ),
            ):
                registry.require_app(name)


class FeatureRegistryTest(unittest.TestCase):
    def setUp(self):
        self.integration = PlainOther()
        self.registry = FeatureRegistry(
            feature_factories=[Plain, Other], integrations=[self.integration]
        )

    def test_rejects_a_variable_that_another_feature_reserved(self):
        class Reserving(BareUnscopedFeature):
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
        class Reserving(BareUnscopedFeature):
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

    def test_rejects_an_integration_with_an_unknown_feature(self):
        with self.assertRaisesRegex(ValueError, "names the unknown feature other"):
            FeatureRegistry(feature_factories=[Plain], integrations=[self.integration])


if __name__ == "__main__":
    unittest.main()
