import unittest
from pathlib import Path
from types import MappingProxyType

from normalbox.builtin_registry import BUILTIN_UNSCOPED_REGISTRY
from normalbox.errors import CommandError
from normalbox.features.base import (
    BindMount,
    ContainerContribution,
    DependencySet,
    EnvEntry,
    NameEffect,
    UnscopedFeatureRegistry,
    WorkspaceVolumeMount,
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
from tests.flavor_fixtures import scope_registry_to_flavor
from tests.trust_fixtures import scope_registry_globally


def _scope_plain_globally():
    return create_feature(Plain).scope_globally(config={}, context="configurations.plain")


def _scope_plain_to_flavor():
    return _scope_plain_globally().scope_to_flavor(
        config={}, context="flavors.f.configurations.plain"
    )


class FeatureTest(unittest.TestCase):
    def test_a_feature_takes_no_integration_by_default(self):
        self.assertEqual(_scope_plain_to_flavor().integrated_feature_names_by_key(), {})

    def test_a_feature_must_define_its_name_effects(self):
        class Unrealmed(BareUnscopedFeature):
            name = "unrealmed"

        with self.assertRaisesRegex(TypeError, "name_effects_by_realm"):
            UnscopedFeatureRegistry(feature_factories=[Unrealmed], integrations=[])

    def test_the_built_in_features_have_their_name_effects(self):
        self.assertEqual(
            {
                name: feature.name_effects_by_realm
                for name, feature in BUILTIN_UNSCOPED_REGISTRY.items()
            },
            {
                "claude": {Realm.HOST: NameEffect.ENABLES, Realm.GUEST: NameEffect.ENABLES},
                "dind": {Realm.HOST: NameEffect.ENABLES, Realm.GUEST: NameEffect.REQUESTS},
                "git": {Realm.HOST: NameEffect.ENABLES},
                "gpu": {Realm.HOST: NameEffect.ENABLES, Realm.GUEST: NameEffect.REQUESTS},
                "ssh": {Realm.HOST: NameEffect.ENABLES},
                "vscode": {Realm.HOST: NameEffect.ENABLES},
            },
        )

    def test_a_feature_has_no_part_by_default(self):
        self.assertIsNone(create_feature(Plain).app())
        self.assertIsNone(_scope_plain_globally().cleanup())
        plain = _scope_plain_to_flavor()
        self.assertIsNone(plain.image_layer())
        self.assertIsNone(plain.container_recipe())


class DependencySetTest(unittest.TestCase):
    def setUp(self):
        self.features = scope_registry_to_flavor(
            scope_registry_globally(
                UnscopedFeatureRegistry(
                    feature_factories=[Plain, ClaudeUnscopedFeature, Other], integrations=[]
                )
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
            DependencySet(features=(self.features["plain"], _scope_plain_to_flavor()))

    def test_gives_the_layers_of_only_the_features_that_have_them(self):
        dependency_set = DependencySet(features=(self.features["plain"], self.features["claude"]))
        self.assertEqual([type(layer) for layer in dependency_set.image_layers], [ClaudeImageLayer])

    def test_gives_the_global_scoped_features_in_the_order_of_the_features(self):
        dependency_set = DependencySet(features=(self.features["plain"], self.features["claude"]))
        self.assertEqual(
            dependency_set.global_scoped_features,
            (
                self.features["claude"].global_scoped_feature,
                self.features["plain"].global_scoped_feature,
            ),
        )


class ContainerContributionTest(unittest.TestCase):
    def test_rejects_2_volumes_of_the_same_name(self):
        with self.assertRaisesRegex(
            ValueError, "^a contribution mounts 2 volumes of the same name$"
        ):
            ContainerContribution(
                mounts=(
                    WorkspaceVolumeMount(name="state", target="/a"),
                    WorkspaceVolumeMount(name="state", target="/b"),
                )
            )

    def test_accepts_volumes_of_different_names_and_bind_mounts(self):
        mounts = (
            WorkspaceVolumeMount(name="state", target="/a"),
            WorkspaceVolumeMount(name="cache", target="/b"),
            BindMount(source=Path("/host/a"), target="/c"),
            BindMount(source=Path("/host/a"), target="/d"),
        )
        self.assertEqual(ContainerContribution(mounts=mounts).mounts, mounts)


class GlobalScopedFeatureRegistryTest(unittest.TestCase):
    def setUp(self):
        self.registry = UnscopedFeatureRegistry(feature_factories=[Plain, Other], integrations=[])

    def test_the_scope_gives_each_feature_of_the_registry(self):
        global_scoped = scope_registry_globally(self.registry)
        self.assertEqual(set(global_scoped), {"plain", "other"})

    def test_finds_the_app_of_a_feature_by_its_name(self):
        registry = scope_registry_globally(
            UnscopedFeatureRegistry(
                feature_factories=[Plain, VscodeUnscopedFeature], integrations=[]
            )
        )
        self.assertIsInstance(registry.find_app("vscode"), VscodeApp)
        self.assertIsNone(registry.find_app("plain"))
        self.assertIsNone(registry.find_app("absent"))

    def test_requires_the_app_of_a_feature_by_its_name(self):
        registry = scope_registry_globally(
            UnscopedFeatureRegistry(
                feature_factories=[Plain, VscodeUnscopedFeature], integrations=[]
            )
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


class FlavorScopedFeatureRegistryTest(unittest.TestCase):
    def setUp(self):
        self.integration = PlainOther()
        self.global_scoped = scope_registry_globally(
            UnscopedFeatureRegistry(
                feature_factories=[Plain, Other], integrations=[self.integration]
            )
        )

    def test_the_scope_gives_each_feature_of_the_registry(self):
        flavor_scoped = scope_registry_to_flavor(
            self.global_scoped, configs={"unknown": {"count": 1}}
        )
        self.assertEqual(set(flavor_scoped), {"plain", "other"})
        self.assertIs(flavor_scoped["plain"].global_scoped_feature, self.global_scoped["plain"])

    def test_a_null_configuration_gives_an_empty_mapping(self):
        self.assertEqual(
            scope_registry_to_flavor(self.global_scoped, configs={"plain": None}),
            scope_registry_to_flavor(self.global_scoped, configs={"plain": {}}),
        )

    def test_rejects_a_configuration_that_a_feature_rejects(self):
        with self.assertRaisesRegex(
            CommandError,
            r"^flavors\.default\.configurations\.plain is not allowed, because feature plain"
            " has no settings in a flavor$",
        ):
            scope_registry_to_flavor(self.global_scoped, configs={"plain": {"a": 1}})

    def test_select_rejects_a_name_outside_the_registry(self):
        with self.assertRaises(KeyError):
            scope_registry_to_flavor(self.global_scoped).select({"plain", "unknown"})

    def test_gives_the_integrations_of_the_global_scoped_registry(self):
        flavor_scoped = scope_registry_to_flavor(self.global_scoped)
        self.assertIs(
            flavor_scoped.find_integration(source="plain", target="other"), self.integration
        )
        self.assertIsNone(flavor_scoped.find_integration(source="other", target="plain"))

    def test_a_feature_gives_the_name_effects_of_its_global_scoped_feature(self):
        self.assertEqual(
            scope_registry_to_flavor(self.global_scoped)["plain"].name_effects_by_realm,
            Plain.name_effects_by_realm,
        )


class UnscopedFeatureRegistryTest(unittest.TestCase):
    def setUp(self):
        self.integration = PlainOther()
        self.registry = UnscopedFeatureRegistry(
            feature_factories=[Plain, Other], integrations=[self.integration]
        )

    def test_rejects_a_variable_that_another_feature_reserved(self):
        class Reserving(BareUnscopedFeature):
            name_effects_by_realm = MappingProxyType(dict.fromkeys(Realm, NameEffect.ENABLES))

            def __init__(self, reservation, *, name):
                self._name = name
                reservation.reserve("SHARED_VAR")

            @property
            def name(self):
                return self._name

        with self.assertRaisesRegex(
            ValueError, "feature second reserves SHARED_VAR, which feature first reserved"
        ):
            UnscopedFeatureRegistry(
                feature_factories=[lambda reservation: Reserving(reservation, name="first")]
                + [lambda reservation: Reserving(reservation, name="second")],
                integrations=[],
            )

    def test_rejects_a_feature_whose_name_is_not_an_entry_name(self):
        class Underscored(BareUnscopedFeature):
            name = "my_feature"
            name_effects_by_realm = MappingProxyType(dict.fromkeys(Realm, NameEffect.ENABLES))

        with self.assertRaisesRegex(ValueError, "a feature has the name 'my_feature'"):
            UnscopedFeatureRegistry(feature_factories=[Underscored], integrations=[])

    def test_the_ledger_gives_the_feature_and_the_name_of_each_handle(self):
        class Reserving(BareUnscopedFeature):
            name = "reserving"
            name_effects_by_realm = MappingProxyType(dict.fromkeys(Realm, NameEffect.ENABLES))

            def __init__(self, reservation):
                self.handles = (reservation.reserve("A_VAR"), reservation.reserve("B_VAR"))

        registry = UnscopedFeatureRegistry(feature_factories=[Reserving], integrations=[])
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
            [entry.env_name for entry in BUILTIN_UNSCOPED_REGISTRY.env_ledger.values()],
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
            UnscopedFeatureRegistry(feature_factories=[Plain], integrations=[self.integration])


if __name__ == "__main__":
    unittest.main()
