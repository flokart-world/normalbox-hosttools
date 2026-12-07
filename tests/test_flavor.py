import unittest
from dataclasses import dataclass

from normalbox.builtin_registry import BUILTIN_REGISTRY
from normalbox.errors import CommandError
from normalbox.feature_selection import parse_unchecked_feature_names
from normalbox.features.base import (
    FeatureRegistry,
    FlavorScopedFeature,
    GlobalScopedFeature,
    Integration,
    UnscopedFeature,
)
from normalbox.features.claude import ClaudeFlavorConfiguration
from normalbox.features.vscode.feature import VscodeFlavorConfiguration
from normalbox.parsing import MappingReader
from normalbox.realm import Realm
from normalbox.trust import parse_trust
from tests.app_fixtures import FakeApp
from tests.feature_fixtures import BareUnscopedFeature
from tests.flavor_fixtures import TRUST_YAML_WITH_FLAVORS, VSCODE_ONLY_FLAVOR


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
    def scope_to_flavor(self, *, config, context):
        return _HostAppFlavorScoped(
            global_scoped_feature=self,
            integrated_names=_parse_integrated_names(config, context=context),
        )


class _HostApp(UnscopedFeature):
    """An app that the host can enable, with the features of its integrations in `features`."""

    name = "host-app"
    allowed_initiators = frozenset({Realm.HOST})

    def app(self):
        return FakeApp()

    def scope_globally(self, *, config, context):
        return _HostAppGlobalScoped(unscoped_feature=self)


class _GuestApp(BareUnscopedFeature):
    name = "guest-app"
    allowed_initiators = frozenset({Realm.GUEST})

    def app(self):
        return FakeApp()


class _GuestOnly(BareUnscopedFeature):
    name = "guest-only"
    allowed_initiators = frozenset({Realm.GUEST})


class _GuestOnlyHostApp(Integration):
    source = _GuestOnly.name
    target = _HostApp.name


_REGISTRY_WITH_REALMS = FeatureRegistry(
    feature_factories=[_HostApp, _GuestApp, _GuestOnly], integrations=[_GuestOnlyHostApp()]
)


def _default_flavor_of(body):
    """Returns the flavor of a workspace without a `flavor` key.

    `body` gives the flavor `default`, which such a workspace uses.
    """
    data = b"flavors:\n  default:\n" + body + b"workspaces:\n  ws:\n    path: /a\n"
    return parse_trust(data, feature_registry=BUILTIN_REGISTRY).workspaces["ws"].flavor


def _configuration_of(flavor, name):
    """Returns the configuration of the feature `name` in `flavor`."""
    return flavor.flavor_scoped_feature_registry[name].configuration


# The flavors are parsed through trust.yaml, because a flavor can take values
# of another flavor through aliases.
class ParseFlavorTest(unittest.TestCase):
    def test_a_flavor_inherits_another_one_with_merge_keys(self):
        trust = parse_trust(TRUST_YAML_WITH_FLAVORS, feature_registry=BUILTIN_REGISTRY)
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
        flavor = _default_flavor_of(
            b"    app: vscode\n"
            b"    configurations:\n"
            b"      claude:\n"
            b"        global:\n"
            b"          copyOnSelect: true\n"
            b"        user:\n"
            b"          model: opus\n"
        )
        self.assertEqual(
            _configuration_of(flavor, "claude"),
            ClaudeFlavorConfiguration(
                global_settings={"copyOnSelect": True}, user_settings={"model": "opus"}
            ),
        )

    def test_ignores_a_configuration_of_a_feature_that_the_host_tools_do_not_have(self):
        flavor = _default_flavor_of(
            b"    app: vscode\n    configurations:\n      gpu:\n        count: 1\n"
        )
        self.assertEqual(flavor, VSCODE_ONLY_FLAVOR)

    def test_gives_an_empty_mapping_to_a_feature_that_it_does_not_configure(self):
        flavor = _default_flavor_of(b"    app: vscode\n")
        self.assertEqual(flavor, VSCODE_ONLY_FLAVOR)

    def test_a_null_entry_in_a_flavor_gives_nothing(self):
        bodies = [
            b"    features:\n    configurations:\n",
            b"    configurations:\n      vscode:\n      claude:\n      dind:\n",
        ]
        for body in bodies:
            with self.subTest(body):
                self.assertEqual(
                    _default_flavor_of(b"    app: vscode\n" + body), VSCODE_ONLY_FLAVOR
                )

    def test_a_feature_without_settings_in_a_flavor_accepts_an_empty_mapping(self):
        flavor = _default_flavor_of(b"    app: vscode\n    configurations:\n      dind: {}\n")
        self.assertEqual(flavor, VSCODE_ONLY_FLAVOR)

    def test_a_null_entry_in_a_configuration_takes_the_default(self):
        flavor = _default_flavor_of(
            b"    app: vscode\n"
            b"    configurations:\n"
            b"      vscode:\n        features:\n        extensions:\n        settings:\n"
            b"      claude:\n        global:\n        user:\n"
        )
        self.assertEqual(_configuration_of(flavor, "vscode"), VscodeFlavorConfiguration())
        self.assertEqual(_configuration_of(flavor, "claude"), ClaudeFlavorConfiguration())

    def test_parses_the_features_of_the_flavor_and_of_the_app(self):
        flavor = _default_flavor_of(
            b"    app: vscode\n"
            b"    features: [claude, dind]\n"
            b"    configurations:\n"
            b"      vscode:\n"
            b"        features: [claude]\n"
        )
        self.assertEqual(flavor.features, {"claude", "dind"})
        self.assertEqual(_configuration_of(flavor, "vscode").features, {"claude"})

    def test_accepts_every_json_value_in_the_settings(self):
        flavor = _default_flavor_of(b"""\
    app: vscode
    configurations:
      vscode:
        settings:
          "a.null": null
          "a.number": [1, -2.5]
          "a.text": "2026-12-05"
          "a.object": {"nested": [{"b": true}]}
""")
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
        flavor = _default_flavor_of(
            b"    app: vscode\n"
            b"    configurations:\n"
            b"      vscode:\n"
            b"        settings: {a: 1}\n"
            b"      claude:\n"
            b"        global: {a: 1}\n"
            b"        user: {a: 1}\n"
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
        flavor = _default_flavor_of(b"""\
    app: vscode
    configurations:
      vscode:
        settings:
          a: &shared [1]
          b: *shared
""")
        self.assertEqual(_configuration_of(flavor, "vscode").settings, {"a": [1], "b": [1]})

    def test_rejects_invalid_flavors(self):
        def flavor_document(body):
            return b"flavors:\n  f:\n    app: vscode\n" + body

        def vscode_document(body):
            return flavor_document(b"    configurations:\n      vscode:\n" + body)

        def settings_document(body):
            return vscode_document(b"        settings:\n" + body)

        settings_context = r"flavors\.f\.configurations\.vscode\.settings"
        cases = {
            "flavors not a mapping": (b"flavors: [f]\n", "flavors must be a mapping"),
            "flavor name in capitals": (
                b"flavors:\n  F:\n    app: vscode\n",
                "flavors has the name 'F'",
            ),
            "flavor not a mapping": (b"flavors:\n  f: vscode\n", "flavors.f must be a mapping"),
            "flavor without app": (
                b"flavors:\n  f:\n    configurations:\n",
                "flavors.f must have the keys: app",
            ),
            "unknown app": (
                b"flavors:\n  f:\n    app: ttyd\n",
                r"flavors\.f\.app must be one of: vscode",
            ),
            "app as a list": (
                b"flavors:\n  f:\n    app: [vscode]\n",
                r"flavors\.f\.app must be one of: vscode",
            ),
            "unknown key in flavor": (
                flavor_document(b"    extensions: [a.b]\n"),
                "flavors.f has unknown keys: 'extensions'",
            ),
            "unknown feature of the flavor": (
                flavor_document(b"    features: [gpu]\n"),
                r"feature 'gpu' in flavors\.f\.features must be one of: claude, dind, git, ssh,"
                " vscode",
            ),
            "app that is not an app": (
                b"flavors:\n  f:\n    app: claude\n",
                r"flavors\.f\.app must be one of: vscode",
            ),
            "feature that adds nothing to vscode": (
                vscode_document(b"        features: [dind]\n"),
                r"feature 'dind' in flavors\.f\.configurations\.vscode\.features has no"
                r" integration with feature vscode",
            ),
            "app in the features of itself": (
                vscode_document(b"        features: [vscode]\n"),
                "feature 'vscode' .* has no integration with feature vscode",
            ),
            "configurations not a mapping": (
                flavor_document(b"    configurations: [vscode]\n"),
                r"flavors\.f\.configurations must be a mapping",
            ),
            "configuration of a feature without one": (
                flavor_document(b"    configurations:\n      dind:\n        root: /run\n"),
                r"flavors\.f\.configurations\.dind is not allowed, because feature dind has no"
                " settings in a flavor",
            ),
            "unknown key in vscode": (
                vscode_document(b"        keybindings: []\n"),
                r"flavors\.f\.configurations\.vscode has unknown keys: 'keybindings'",
            ),
            "unknown key in claude": (
                flavor_document(b"    configurations:\n      claude:\n        settings: {}\n"),
                r"flavors\.f\.configurations\.claude has unknown keys: 'settings'",
            ),
            "features not a list": (
                vscode_document(b"        features: claude\n"),
                r"flavors\.f\.configurations\.vscode\.features must be a list",
            ),
            "unknown feature": (
                vscode_document(b"        features: [gpu]\n"),
                r"feature 'gpu' in flavors\.f\.configurations\.vscode\.features must be one of:"
                " claude, dind, git, ssh, vscode",
            ),
            "feature twice": (
                vscode_document(b"        features: [claude, claude]\n"),
                r"flavors\.f\.configurations\.vscode\.features has 'claude' twice",
            ),
            "feature not a string": (
                vscode_document(b"        features: [1]\n"),
                r"flavors\.f\.configurations\.vscode\.features has an item of type int",
            ),
            "invalid extension": (
                vscode_document(b"        extensions: [rust-analyzer]\n"),
                r"has an invalid item: 'rust-analyzer'\. An item must have the form"
                r" publisher\.name\[@version\]",
            ),
            "settings not a mapping": (
                vscode_document(b"        settings: [a]\n"),
                f"{settings_context} must be a mapping",
            ),
            "global not a mapping": (
                flavor_document(b"    configurations:\n      claude:\n        global: true\n"),
                r"flavors\.f\.configurations\.claude\.global must be a mapping",
            ),
            "user not a mapping": (
                flavor_document(b"    configurations:\n      claude:\n        user: true\n"),
                r"flavors\.f\.configurations\.claude\.user must be a mapping",
            ),
            "date": (
                settings_document(b"          a: 2026-12-05\n"),
                f"{settings_context}\\['a'\\] has a value of type date, which JSON cannot hold",
            ),
            "binary": (
                settings_document(b"          a: !!binary AA==\n"),
                "has a value of type bytes, which JSON cannot hold",
            ),
            "set": (
                settings_document(b"          a: !!set {b: null}\n"),
                "has a value of type set, which JSON cannot hold",
            ),
            "not a number": (
                settings_document(b"          a: .nan\n"),
                "has the number nan, which JSON cannot hold",
            ),
            "infinity in a list": (
                settings_document(b"          a: [0, -.inf]\n"),
                f"{settings_context}\\['a'\\]\\[1\\] has the number -inf",
            ),
            "key not a string": (
                settings_document(b"          1: a\n"),
                f"{settings_context} has a key of type int",
            ),
            "nested key not a string": (
                settings_document(b"          a: {true: b}\n"),
                f"{settings_context}\\['a'\\] has a key of type bool",
            ),
            "list that contains itself": (
                settings_document(b"          a: &a [*a]\n"),
                f"{settings_context}\\['a'\\]\\[0\\] contains itself",
            ),
        }
        for label, (data, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                parse_trust(data, feature_registry=BUILTIN_REGISTRY)


class FlavorRealmTest(unittest.TestCase):
    def test_rejects_each_place_that_enables_a_feature_that_the_host_cannot_enable(self):
        cases = {
            "app": (b"    app: guest-app\n", r"flavors\.f\.app"),
            "features": (
                b"    app: host-app\n    features: [guest-only]\n",
                r"flavors\.f\.features",
            ),
            "features of the configuration of the app": (
                b"    app: host-app\n"
                b"    configurations:\n"
                b"      host-app:\n"
                b"        features: [guest-only]\n",
                r"flavors\.f\.configurations\.host-app\.features",
            ),
        }
        for label, (body, context) in cases.items():
            with (
                self.subTest(label),
                self.assertRaisesRegex(
                    CommandError, f"feature '[a-z-]+' in {context} cannot be enabled by the host"
                ),
            ):
                parse_trust(b"flavors:\n  f:\n" + body, feature_registry=_REGISTRY_WITH_REALMS)

    def test_accepts_a_feature_that_the_host_can_enable_in_each_place(self):
        flavor = _default_flavor_of(
            b"    app: vscode\n"
            b"    features: [dind]\n"
            b"    configurations:\n"
            b"      vscode:\n"
            b"        features: [claude]\n"
        )
        self.assertEqual(flavor.features, {"dind"})


if __name__ == "__main__":
    unittest.main()
