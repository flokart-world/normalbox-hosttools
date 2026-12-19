import unittest
from dataclasses import dataclass
from types import MappingProxyType

from normalbox.builtin_registry import BUILTIN_UNSCOPED_REGISTRY
from normalbox.errors import CommandError
from normalbox.feature_selection import parse_unchecked_feature_names
from normalbox.features.base import (
    FlavorScopedFeature,
    GlobalScopedFeature,
    Integration,
    NameEffect,
    UnscopedFeature,
    UnscopedFeatureRegistry,
)
from normalbox.features.claude import ClaudeFlavorConfiguration
from normalbox.features.vscode.feature import VscodeFlavorConfiguration
from normalbox.parsing import MappingReader
from normalbox.realm import Realm
from normalbox.trust import parse_trust
from tests.app_fixtures import FakeApp
from tests.feature_fixtures import BareUnscopedFeature
from tests.flavor_fixtures import TRUST_YAML_WITH_FLAVORS, VSCODE_ONLY_FLAVOR
from tests.yaml_fixtures import yaml_document


def _parse_integrated_names(value, *, context):
    with MappingReader(context=context, value=value) as reader:
        return reader.optional(
            key="features", parse=parse_unchecked_feature_names, default=frozenset()
        )


@dataclass(frozen=True, kw_only=True)
class _HostAppFlavorScoped(FlavorScopedFeature):
    integrated_names: frozenset[str]

    def integrated_feature_names_by_key(self):
        return {"features": self.integrated_names}


@dataclass(frozen=True, kw_only=True)
class _HostAppGlobalScoped(GlobalScopedFeature):
    def paths_that_no_workspace_may_overlap(self):
        return ()

    def scope_to_flavor(self, *, config, context):
        return _HostAppFlavorScoped(
            global_scoped_feature=self,
            integrated_names=_parse_integrated_names(config, context=context),
        )


class _HostApp(UnscopedFeature):
    name = "host-app"
    name_effects_by_realm = MappingProxyType({Realm.HOST: NameEffect.ENABLES})

    def app(self):
        return FakeApp()

    def scope_globally(self, *, config, context):
        return _HostAppGlobalScoped(unscoped_feature=self)


class _GuestApp(BareUnscopedFeature):
    name = "guest-app"
    name_effects_by_realm = MappingProxyType({Realm.GUEST: NameEffect.ENABLES})

    def app(self):
        return FakeApp()


class _GuestOnly(BareUnscopedFeature):
    name = "guest-only"
    name_effects_by_realm = MappingProxyType({Realm.GUEST: NameEffect.ENABLES})


class _GuestOnlyHostApp(Integration):
    source = _GuestOnly.name
    target = _HostApp.name


_REGISTRY_WITH_REALMS = UnscopedFeatureRegistry(
    feature_factories=[_HostApp, _GuestApp, _GuestOnly], integrations=[_GuestOnlyHostApp()]
)


def _parse_workspace_flavor(document):
    return (
        parse_trust(document, unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY)
        .workspaces["ws"]
        .flavor
    )


def _parse_default_flavor(flavor_mapping):
    return _parse_workspace_flavor(
        yaml_document(
            {"flavors": {"default": flavor_mapping}, "workspaces": {"ws": {"path": "/a"}}}
        )
    )


def _settings_text_document(settings_text):
    return (
        b"flavors: {f: {app: vscode, configurations: {vscode: {settings: "
        + settings_text
        + b"}}}}\nworkspaces: {ws: {path: /a, flavor: f}}\n"
    )


def _configuration_of(flavor, name):
    return flavor.flavor_scoped_feature_registry[name].configuration


# The flavors are parsed through trust.yaml, because a flavor can take values
# of another flavor through aliases.
class ParseFlavorTest(unittest.TestCase):
    def test_a_flavor_inherits_another_one_with_merge_keys(self):
        trust = parse_trust(
            TRUST_YAML_WITH_FLAVORS, unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY
        )
        flavor = trust.workspaces["rx-devcontainer"].flavor
        self.assertEqual(flavor.app_name, "vscode")
        self.assertEqual(flavor.features, {"dind"})
        self.assertEqual(
            _configuration_of(flavor, "vscode"),
            VscodeFlavorConfiguration(
                features=frozenset({"claude"}),
                extensions=("rust-lang.rust-analyzer",),
                settings={"claudeCode.useTerminal": True},
            ),
        )
        self.assertEqual(
            _configuration_of(flavor, "claude"),
            ClaudeFlavorConfiguration(global_settings={"leftArrowOpensAgents": False}),
        )

    def test_keeps_a_configuration_that_the_flavor_does_not_use(self):
        flavor = _parse_default_flavor(
            {
                "app": "vscode",
                "configurations": {
                    "claude": {"global": {"copyOnSelect": True}, "user": {"model": "opus"}}
                },
            }
        )
        self.assertEqual(
            _configuration_of(flavor, "claude"),
            ClaudeFlavorConfiguration(
                global_settings={"copyOnSelect": True}, user_settings={"model": "opus"}
            ),
        )

    def test_ignores_a_configuration_of_a_feature_that_the_host_tools_do_not_have(self):
        flavor = _parse_default_flavor(
            {"app": "vscode", "configurations": {"unknown": {"count": 1}}}
        )
        self.assertEqual(flavor, VSCODE_ONLY_FLAVOR)

    def test_gives_an_empty_mapping_to_a_feature_that_it_does_not_configure(self):
        flavor = _parse_default_flavor({"app": "vscode"})
        self.assertEqual(flavor, VSCODE_ONLY_FLAVOR)

    def test_a_null_entry_in_a_flavor_gives_nothing(self):
        entries = [
            {"features": None, "configurations": None},
            {"configurations": {"vscode": None, "claude": None, "dind": None}},
        ]
        for entry in entries:
            with self.subTest(entry):
                self.assertEqual(
                    _parse_default_flavor({"app": "vscode", **entry}), VSCODE_ONLY_FLAVOR
                )

    def test_a_feature_without_settings_in_a_flavor_accepts_an_empty_mapping(self):
        flavor = _parse_default_flavor({"app": "vscode", "configurations": {"dind": {}}})
        self.assertEqual(flavor, VSCODE_ONLY_FLAVOR)

    def test_a_null_entry_in_a_configuration_takes_the_default(self):
        flavor = _parse_default_flavor(
            {
                "app": "vscode",
                "configurations": {
                    "vscode": {"features": None, "extensions": None, "settings": None},
                    "claude": {"global": None, "user": None},
                },
            }
        )
        self.assertEqual(_configuration_of(flavor, "vscode"), VscodeFlavorConfiguration())
        self.assertEqual(_configuration_of(flavor, "claude"), ClaudeFlavorConfiguration())

    def test_parses_the_features_of_the_flavor_and_of_the_app(self):
        flavor = _parse_default_flavor(
            {
                "app": "vscode",
                "features": ["claude", "dind"],
                "configurations": {"vscode": {"features": ["claude"]}},
            }
        )
        self.assertEqual(flavor.features, {"claude", "dind"})
        self.assertEqual(_configuration_of(flavor, "vscode").features, {"claude"})

    def test_accepts_every_json_value_in_the_settings(self):
        flavor = _parse_workspace_flavor(
            _settings_text_document(
                b'{"a.null": null, "a.number": [1, -2.5], "a.text": "2026-12-05",'
                b' "a.object": {"nested": [{"b": true}]}}'
            )
        )
        self.assertEqual(
            _configuration_of(flavor, "vscode").settings,
            {
                "a.null": None,
                "a.number": [1, -2.5],
                "a.text": "2026-12-05",
                "a.object": {"nested": [{"b": True}]},
            },
        )

    def test_settings_are_read_only_at_the_top_level(self):
        flavor = _parse_default_flavor(
            {
                "app": "vscode",
                "configurations": {
                    "vscode": {"settings": {"a": 1}},
                    "claude": {"global": {"a": 1}, "user": {"a": 1}},
                },
            }
        )
        for settings in (
            _configuration_of(flavor, "vscode").settings,
            _configuration_of(flavor, "claude").global_settings,
            _configuration_of(flavor, "claude").user_settings,
        ):
            with self.subTest(settings), self.assertRaises(TypeError):
                settings["a"] = 2

    def test_settings_of_a_direct_construction_are_read_only_at_the_top_level(self):
        source = {"a": 1}
        for settings in (
            VscodeFlavorConfiguration(settings=source).settings,
            ClaudeFlavorConfiguration(global_settings=source).global_settings,
            ClaudeFlavorConfiguration(user_settings=source).user_settings,
            VscodeFlavorConfiguration().settings,
        ):
            with self.subTest(settings), self.assertRaises(TypeError):
                settings["a"] = 2

    def test_settings_keep_a_value_that_2_keys_share(self):
        flavor = _parse_workspace_flavor(_settings_text_document(b"{a: &shared [1], b: *shared}"))
        self.assertEqual(_configuration_of(flavor, "vscode").settings, {"a": [1], "b": [1]})

    def test_parses_the_size_of_dev_shm_in_bytes(self):
        cases = {"256m": 256 * 2**20, "1g": 2**30, "1024m": 2**30}
        for value, size in cases.items():
            with self.subTest(value):
                flavor = _parse_default_flavor({"app": "vscode", "shm_size": value})
                self.assertEqual(flavor.shm_size, size)

    def test_a_flavor_without_a_size_of_dev_shm_has_none(self):
        for entry in [{}, {"shm_size": None}]:
            with self.subTest(entry):
                flavor = _parse_default_flavor({"app": "vscode", **entry})
                self.assertIsNone(flavor.shm_size)

    def test_rejects_invalid_sizes_of_dev_shm(self):
        values = [256, "256", "256M", "256k", "0m", "0256m", "1.5g", "-1m", "256 m"]
        for value in values:
            with (
                self.subTest(value),
                self.assertRaisesRegex(
                    CommandError,
                    r"flavors\.default\.shm_size must be a positive integer with the unit m or g",
                ),
            ):
                _parse_default_flavor({"app": "vscode", "shm_size": value})

    def test_rejects_invalid_flavors(self):
        def flavor_document(entries):
            return yaml_document({"flavors": {"f": {"app": "vscode", **entries}}})

        def vscode_document(configuration):
            return flavor_document({"configurations": {"vscode": configuration}})

        settings_context = r"flavors\.f\.configurations\.vscode\.settings"
        cases = {
            "flavors not a mapping": (
                yaml_document({"flavors": ["f"]}),
                "flavors must be a mapping",
            ),
            "flavor name in capitals": (
                yaml_document({"flavors": {"F": {"app": "vscode"}}}),
                "flavors has the name 'F'",
            ),
            "flavor not a mapping": (
                yaml_document({"flavors": {"f": "vscode"}}),
                "flavors.f must be a mapping",
            ),
            "flavor without app": (
                yaml_document({"flavors": {"f": {"configurations": None}}}),
                "flavors.f must have the keys: app",
            ),
            "unknown app": (
                yaml_document({"flavors": {"f": {"app": "ttyd"}}}),
                r"flavors\.f\.app must be one of: vscode",
            ),
            "app as a list": (
                yaml_document({"flavors": {"f": {"app": ["vscode"]}}}),
                r"flavors\.f\.app must be one of: vscode",
            ),
            "unknown key in flavor": (
                flavor_document({"extensions": ["a.b"]}),
                "flavors.f has unknown keys: 'extensions'",
            ),
            "unknown feature of the flavor": (
                flavor_document({"features": ["unknown"]}),
                r"feature 'unknown' in flavors\.f\.features must be one of: claude, dind, git, gpu,"
                " ssh, vscode",
            ),
            "app that is not an app": (
                yaml_document({"flavors": {"f": {"app": "claude"}}}),
                r"flavors\.f\.app must be one of: vscode",
            ),
            "feature that adds nothing to vscode": (
                vscode_document({"features": ["dind"]}),
                r"feature 'dind' in flavors\.f\.configurations\.vscode\.features has no"
                r" integration with feature vscode",
            ),
            "app in the features of itself": (
                vscode_document({"features": ["vscode"]}),
                "feature 'vscode' .* has no integration with feature vscode",
            ),
            "configurations not a mapping": (
                flavor_document({"configurations": ["vscode"]}),
                r"flavors\.f\.configurations must be a mapping",
            ),
            "configuration of a feature without one": (
                flavor_document({"configurations": {"dind": {"root": "/run"}}}),
                r"flavors\.f\.configurations\.dind is not allowed, because feature dind has no"
                " settings in a flavor",
            ),
            "unknown key in vscode": (
                vscode_document({"keybindings": []}),
                r"flavors\.f\.configurations\.vscode has unknown keys: 'keybindings'",
            ),
            "unknown key in claude": (
                flavor_document({"configurations": {"claude": {"settings": {}}}}),
                r"flavors\.f\.configurations\.claude has unknown keys: 'settings'",
            ),
            "features not a list": (
                vscode_document({"features": "claude"}),
                r"flavors\.f\.configurations\.vscode\.features must be a list",
            ),
            "unknown feature": (
                vscode_document({"features": ["unknown"]}),
                r"feature 'unknown' in flavors\.f\.configurations\.vscode\.features must be one of:"
                " claude, dind, git, gpu, ssh, vscode",
            ),
            "feature twice": (
                vscode_document({"features": ["claude", "claude"]}),
                r"flavors\.f\.configurations\.vscode\.features has 'claude' twice",
            ),
            "feature not a string": (
                vscode_document({"features": [1]}),
                r"flavors\.f\.configurations\.vscode\.features has an item of type int",
            ),
            "invalid extension": (
                vscode_document({"extensions": ["rust-analyzer"]}),
                r"has an invalid item: 'rust-analyzer'\. An item must have the form"
                r" publisher\.name\[@version\]",
            ),
            "settings not a mapping": (
                vscode_document({"settings": ["a"]}),
                f"{settings_context} must be a mapping",
            ),
            "global not a mapping": (
                flavor_document({"configurations": {"claude": {"global": True}}}),
                r"flavors\.f\.configurations\.claude\.global must be a mapping",
            ),
            "user not a mapping": (
                flavor_document({"configurations": {"claude": {"user": True}}}),
                r"flavors\.f\.configurations\.claude\.user must be a mapping",
            ),
            "date": (
                _settings_text_document(b"{a: 2026-12-05}"),
                f"{settings_context}\\['a'\\] has a value of type date, which JSON cannot hold",
            ),
            "binary": (
                _settings_text_document(b"{a: !!binary AA==}"),
                "has a value of type bytes, which JSON cannot hold",
            ),
            "set": (
                _settings_text_document(b"{a: !!set {b: null}}"),
                "has a value of type set, which JSON cannot hold",
            ),
            "not a number": (
                _settings_text_document(b"{a: .nan}"),
                "has the number nan, which JSON cannot hold",
            ),
            "infinity in a list": (
                _settings_text_document(b"{a: [0, -.inf]}"),
                f"{settings_context}\\['a'\\]\\[1\\] has the number -inf",
            ),
            "key not a string": (
                _settings_text_document(b"{1: a}"),
                f"{settings_context} has a key of type int",
            ),
            "nested key not a string": (
                _settings_text_document(b"{a: {true: b}}"),
                f"{settings_context}\\['a'\\] has a key of type bool",
            ),
            "list that contains itself": (
                _settings_text_document(b"{a: &a [*a]}"),
                f"{settings_context}\\['a'\\]\\[0\\] contains itself",
            ),
        }
        for label, (data, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                parse_trust(data, unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY)


class FlavorRealmTest(unittest.TestCase):
    def test_rejects_each_place_that_enables_a_feature_that_the_host_cannot_enable(self):
        cases = {
            "app": ({"app": "guest-app"}, r"flavors\.f\.app"),
            "features": (
                {"app": "host-app", "features": ["guest-only"]},
                r"flavors\.f\.features",
            ),
            "features of the configuration of the app": (
                {"app": "host-app", "configurations": {"host-app": {"features": ["guest-only"]}}},
                r"flavors\.f\.configurations\.host-app\.features",
            ),
        }
        for label, (flavor_mapping, context) in cases.items():
            with (
                self.subTest(label),
                self.assertRaisesRegex(
                    CommandError, f"feature '[a-z-]+' in {context} cannot be enabled by the host"
                ),
            ):
                parse_trust(
                    yaml_document({"flavors": {"f": flavor_mapping}}),
                    unscoped_feature_registry=_REGISTRY_WITH_REALMS,
                )

    def test_accepts_a_feature_that_the_host_can_enable_in_each_place(self):
        flavor = _parse_default_flavor(
            {
                "app": "vscode",
                "features": ["dind"],
                "configurations": {"vscode": {"features": ["claude"]}},
            }
        )
        self.assertEqual(flavor.features, {"dind"})


if __name__ == "__main__":
    unittest.main()
