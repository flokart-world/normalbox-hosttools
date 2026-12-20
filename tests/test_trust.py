import os
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from unittest import mock

from normalbox.builtin_registry import BUILTIN_UNSCOPED_REGISTRY
from normalbox.cdi_device_name import CdiDeviceName
from normalbox.errors import CommandError
from normalbox.features.base import (
    FlavorScopedFeature,
    GlobalScopedFeature,
    NameEffect,
    UnscopedFeature,
    UnscopedFeatureRegistry,
)
from normalbox.features.claude import ClaudeGlobalConfiguration
from normalbox.features.dind import DindGlobalConfiguration
from normalbox.features.git import GitGlobalConfiguration, GitName
from normalbox.features.gpu import GpuGlobalConfiguration
from normalbox.features.ssh import SshGlobalConfiguration
from normalbox.host_name import HostName
from normalbox.parsing import MissingKey
from normalbox.realm import Realm
from normalbox.trust import (
    BearerType,
    CncfDistributionType,
    CustomType,
    Upstream,
    UpstreamAccess,
    UpstreamUrl,
    load_trust,
    parse_trust,
)
from tests import TESTS_ROOT
from tests.app_fixtures import FakeApp
from tests.flavor_fixtures import DEFAULT_FLAVOR, TRUST_YAML_WITH_FLAVORS
from tests.yaml_fixtures import yaml_document


def _default_flavors_mapping():
    return {"default": {"app": "vscode"}}


FULL = (TESTS_ROOT / "trust" / "full.yaml").read_bytes()


@dataclass(frozen=True, kw_only=True)
class _CheckedAppGlobalScoped(GlobalScopedFeature):
    configuration: object
    checks: list

    def paths_that_no_workspace_may_overlap(self):
        return ()

    def scope_to_flavor(self, *, config, context):
        self.checks.append((context, config, self.configuration))
        if config == "bad":
            raise CommandError(f"{context} is bad")
        return FlavorScopedFeature(global_scoped_feature=self)


class _CheckedApp(UnscopedFeature):
    name = "checked-app"
    name_effects_by_realm = MappingProxyType({Realm.HOST: NameEffect.ENABLES})

    def __init__(self, reservation):
        self.checks = []

    def app(self):
        return FakeApp()

    def scope_globally(self, *, config, context):
        return _CheckedAppGlobalScoped(
            unscoped_feature=self, configuration=config, checks=self.checks
        )


def _global_configurations(trust):
    return {
        name: feature.configuration
        for name, feature in trust.global_scoped_feature_registry.items()
        if hasattr(feature, "configuration")
    }


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()

    def write(self, data, *, name, mode):
        path = self.base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.chmod(path, mode)
        return path


# The configurations in the global scope that the built-in features get
# when trust.yaml gives them none.
_EMPTY_GLOBAL_CONFIGURATIONS = {
    "claude": ClaudeGlobalConfiguration(),
    "dind": DindGlobalConfiguration(
        root=MissingKey(context="configurations.dind", key="root"),
        command=MissingKey(context="configurations.dind", key="command"),
    ),
    "git": GitGlobalConfiguration(system=MissingKey(context="configurations.git", key="system")),
    "gpu": GpuGlobalConfiguration(devices=MissingKey(context="configurations.gpu", key="devices")),
    "ssh": SshGlobalConfiguration(agents=MissingKey(context="configurations.ssh", key="agents")),
}


class ParseTrustTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"HOME": "/home/person"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_empty_file_grants_nothing(self):
        trust = parse_trust(b"", unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY)
        self.assertEqual(set(trust.global_scoped_feature_registry), set(BUILTIN_UNSCOPED_REGISTRY))
        self.assertEqual(_global_configurations(trust), _EMPTY_GLOBAL_CONFIGURATIONS)
        self.assertEqual(trust.workspaces, {})

    def test_the_builder_has_no_apparmor_profile_without_the_setting(self):
        for document in ({}, {"builder": None}, {"builder": {}}):
            with self.subTest(document=document):
                trust = parse_trust(
                    yaml_document(document), unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY
                )
                self.assertIsNone(trust.builder_apparmor_profile_name)

    def test_reads_the_apparmor_profile_of_the_builder(self):
        trust = parse_trust(
            yaml_document({"builder": {"apparmor": "normalbox-builder"}}),
            unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
        )
        self.assertEqual(trust.builder_apparmor_profile_name, "normalbox-builder")

    def test_a_configuration_of_a_feature_that_the_host_tools_do_not_have_is_ignored(self):
        trust = parse_trust(
            yaml_document({"configurations": {"unknown": {"count": 1}}}),
            unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
        )
        self.assertEqual(set(trust.global_scoped_feature_registry), set(BUILTIN_UNSCOPED_REGISTRY))
        self.assertEqual(_global_configurations(trust), _EMPTY_GLOBAL_CONFIGURATIONS)

    def test_a_null_configuration_in_the_global_scope_gives_an_empty_mapping(self):
        trust = parse_trust(
            yaml_document({"configurations": {"claude": None, "dind": None}}),
            unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
        )
        self.assertEqual(
            trust.global_scoped_feature_registry["dind"].configuration,
            _EMPTY_GLOBAL_CONFIGURATIONS["dind"],
        )

    def test_a_feature_without_settings_accepts_an_empty_mapping(self):
        parse_trust(
            yaml_document({"configurations": {"claude": {}}}),
            unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
        )

    def test_parses_every_section(self):
        trust = parse_trust(FULL, unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY)
        self.assertEqual(
            _global_configurations(trust),
            {
                "claude": ClaudeGlobalConfiguration(
                    config_dir=Path("/home/person/devcontainer-home/.claude")
                ),
                "dind": DindGlobalConfiguration(
                    root=Path("/run/dockerbot"),
                    command=("sudo", "dind-control"),
                ),
                "git": GitGlobalConfiguration(
                    system={
                        GitName(section="user", subsection=None, variable="name"): "AI of Example"
                    }
                ),
                "gpu": GpuGlobalConfiguration(devices=(CdiDeviceName("nvidia.com/gpu=all"),)),
                "ssh": SshGlobalConfiguration(
                    agents={"gundam": Path("/run/user/1000/gundam.sock")}
                ),
            },
        )
        grant = trust.workspaces["rx-devcontainer"]
        self.assertEqual(grant.name, "rx-devcontainer")
        self.assertEqual(grant.path, Path("/src/rx-devcontainer"))
        self.assertEqual(
            grant.upstreams["gitlab"],
            Upstream(
                name="gitlab",
                type=BearerType(),
                url=UpstreamUrl.parse("https://gitlab.example.com"),
                secret_path=Path("/home/person/secrets/gitlab"),
            ),
        )
        self.assertEqual(
            grant.upstreams["rxkv"].url, UpstreamUrl(HostName("rxkv.example.com"), 8443)
        )
        self.assertEqual(
            grant.upstreams["backlog"],
            Upstream(
                name="backlog",
                type=CustomType("Backlog-API-Key"),
                url=UpstreamUrl.parse("https://example.backlog.com"),
                secret_path=Path("/secrets/backlog"),
                read_only=True,
            ),
        )
        self.assertEqual(
            grant.upstreams["stripe-test"],
            Upstream(
                name="stripe-test",
                type=BearerType(),
                url=UpstreamUrl.parse("https://api.stripe.com"),
                secret_path=Path("/secrets/stripe-test"),
                access=UpstreamAccess.INTERCEPT,
            ),
        )
        self.assertEqual(
            grant.upstreams["gitlab-containers"],
            Upstream(
                name="gitlab-containers",
                type=CncfDistributionType(),
                url=UpstreamUrl(HostName("gitlab.example.com"), 5050),
                secret_path=Path("/secrets/gitlab-containers"),
                access=UpstreamAccess.INTERCEPT,
            ),
        )
        plain = trust.workspaces["plain"]
        self.assertEqual(dict(plain.upstreams), {})

    def test_an_upstream_of_cncf_distribution_has_access_intercept_by_default(self):
        for access in ({}, {"access": "intercept"}):
            with self.subTest(access):
                definition = {"type": "cncf-distribution", "url": "https://a", "secret": "/s"}
                trust = parse_trust(
                    yaml_document(
                        {
                            "flavors": _default_flavors_mapping(),
                            "upstreams": {"gitlab-containers": definition | access},
                            "workspaces": {"a": {"path": "/a", "upstreams": ["gitlab-containers"]}},
                        }
                    ),
                    unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
                )
                self.assertIs(
                    trust.workspaces["a"].upstreams["gitlab-containers"].access,
                    UpstreamAccess.INTERCEPT,
                )

    def test_grants_the_origins_of_the_callback_sites(self):
        trust = parse_trust(FULL, unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY)
        self.assertEqual(
            trust.workspaces["rx-devcontainer"].callback_origins,
            {"https://claude.ai", "https://platform.claude.com", "https://login.example.com:8443"},
        )
        self.assertEqual(trust.workspaces["plain"].callback_origins, frozenset())

    def test_accepts_an_origin_with_an_ipv6_address(self):
        data = yaml_document(
            {
                "flavors": _default_flavors_mapping(),
                "callback_sites": {"local": ["https://[::1]:8443"]},
                "workspaces": {"ws": {"path": "/a", "callback_sites": ["local"]}},
            }
        )
        self.assertEqual(
            parse_trust(data, unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY)
            .workspaces["ws"]
            .callback_origins,
            {"https://[::1]:8443"},
        )

    def test_accepts_names_of_1_to_63_characters(self):
        for name in ("a", "a" * 63, "rx-devcontainer", "0x"):
            with self.subTest(name):
                data = yaml_document(
                    {"flavors": _default_flavors_mapping(), "workspaces": {name: {"path": "/a"}}}
                )
                self.assertIn(
                    name,
                    parse_trust(
                        data, unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY
                    ).workspaces,
                )

    def test_selects_only_requested_upstreams(self):
        grant = parse_trust(FULL, unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY).workspaces[
            "rx-devcontainer"
        ]
        self.assertEqual([upstream.name for upstream in grant.select_upstreams(["rxkv"])], ["rxkv"])
        self.assertEqual(grant.select_upstreams([]), ())

    def test_rejects_upstreams_beyond_the_grant(self):
        trust = parse_trust(FULL, unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY)
        cases = {
            "not granted to the workspace": ("plain", ["gitlab"], "'gitlab'"),
            "not defined at all": ("rx-devcontainer", ["gitlab", "github"], "upstreams: 'github'"),
        }
        for label, (name, requested, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                trust.workspaces[name].select_upstreams(requested)

    def test_grants_are_read_only(self):
        trust = parse_trust(FULL, unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY)
        with self.assertRaises(TypeError):
            trust.workspaces["other"] = trust.workspaces["plain"]
        with self.assertRaises(TypeError):
            trust.workspaces["plain"].upstreams["gitlab"] = None

    def test_a_workspace_without_a_flavor_uses_the_flavor_default(self):
        self.assertEqual(
            parse_trust(
                TRUST_YAML_WITH_FLAVORS, unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY
            )
            .workspaces["other"]
            .flavor,
            DEFAULT_FLAVOR,
        )

    def test_accepts_workspaces_of_which_none_is_inside_another(self):
        paths = {"a": "/src/a", "ab": "/src/ab", "c": "/src/x/c"}
        trust = parse_trust(
            yaml_document(
                {
                    "flavors": _default_flavors_mapping(),
                    "workspaces": {name: {"path": path} for name, path in paths.items()},
                }
            ),
            unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
        )
        self.assertEqual(
            {name: os.fspath(grant.path) for name, grant in trust.workspaces.items()}, paths
        )

    def test_rejects_an_undefined_flavor(self):
        cases = {
            "undefined flavor": (
                yaml_document({"workspaces": {"ws": {"path": "/a", "flavor": "rust"}}}),
                "workspace ws has an undefined flavor: 'rust'",
            ),
            "no flavor without the flavor named default": (
                yaml_document(
                    {"flavors": {"plain": {"app": "vscode"}}, "workspaces": {"ws": {"path": "/a"}}}
                ),
                "workspace ws names no flavor, so flavors must define default",
            ),
            "null flavor without the flavor named default": (
                yaml_document({"workspaces": {"ws": {"path": "/a", "flavor": None}}}),
                "workspace ws names no flavor, so flavors must define default",
            ),
            "flavor as a list": (
                TRUST_YAML_WITH_FLAVORS.replace(b"flavor: rust", b"flavor: [rust]"),
                r"workspace rx-devcontainer has an undefined flavor: \['rust'\]",
            ),
        }
        for label, (data, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                parse_trust(data, unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY)

    def test_rejects_invalid_files(self):
        # Each case names text that this project writes for the rule of that
        # case, so a case cannot pass by failing elsewhere.
        def workspace(grant):
            return yaml_document({"workspaces": {"ws": grant}})

        def upstream(definition):
            return yaml_document({"upstreams": {"gitlab": definition}})

        def callback_site_document(origin):
            return yaml_document({"callback_sites": {"site": [origin]}})

        origin_error = "origin of callback_site site must be an https origin"
        cases = {
            "not valid YAML": (b"workspaces: [\n", "not valid YAML"),
            "not UTF-8": (b"workspaces: \xff\n", "trust.yaml is not UTF-8"),
            "not a mapping": (yaml_document(["a"]), "trust.yaml must be a mapping"),
            "unknown key": (
                yaml_document({"mounts": ["/"]}),
                "trust.yaml has unknown keys: 'mounts'",
            ),
            "home": (
                yaml_document({"home": "/h"}),
                "trust.yaml has unknown keys: 'home'",
            ),
            "dind_root": (
                yaml_document({"dind_root": "/run"}),
                "trust.yaml has unknown keys: 'dind_root'",
            ),
            "builder not a mapping": (
                yaml_document({"builder": ["normalbox-builder"]}),
                "builder must be a mapping",
            ),
            "unknown key in builder": (
                yaml_document({"builder": {"seccomp_profile": "a"}}),
                "builder has unknown keys: 'seccomp_profile'",
            ),
            "apparmor profile that is not a string": (
                yaml_document({"builder": {"apparmor": 1}}),
                r"builder\.apparmor must be the name of an AppArmor profile",
            ),
            "empty apparmor profile": (
                yaml_document({"builder": {"apparmor": ""}}),
                r"builder\.apparmor must be the name of an AppArmor profile",
            ),
            "configurations not a mapping": (
                yaml_document({"configurations": ["dind"]}),
                "configurations must be a mapping",
            ),
            "empty list as the configuration of a feature": (
                yaml_document({"configurations": {"dind": []}}),
                r"^configurations\.dind must be a mapping$",
            ),
            "configuration of a feature without one in the global scope": (
                yaml_document({"configurations": {"vscode": {"cooldown": "3d"}}}),
                r"configurations\.vscode is not allowed, because feature vscode has no settings"
                " in the global scope",
            ),
            "unknown key in the configuration of claude": (
                yaml_document({"configurations": {"claude": {"model": "opus"}}}),
                r"configurations\.claude has unknown keys: 'model'",
            ),
            "relative config_dir of claude": (
                yaml_document({"configurations": {"claude": {"config_dir": ".claude"}}}),
                r"configurations\.claude\.config_dir must be an absolute path",
            ),
            "relative root of dind": (
                yaml_document({"configurations": {"dind": {"root": "run"}}}),
                r"configurations\.dind\.root must be an absolute path",
            ),
            "cooldown": (
                yaml_document({"cooldown": {"vscode": "3d"}}),
                "trust.yaml has unknown keys: 'cooldown'",
            ),
            "ssh_agents": (
                yaml_document({"ssh_agents": {"a": "/a.sock"}}),
                "trust.yaml has unknown keys: 'ssh_agents'",
            ),
            "workspace name with slash": (
                yaml_document({"workspaces": {"a/b": {"path": "/a"}}}),
                "the name 'a/b'",
            ),
            "workspace name ending with a hyphen": (
                yaml_document({"workspaces": {"ws-": {"path": "/a"}}}),
                "the name 'ws-'. A name must have 1 to 63 .* must not start or end with '-'",
            ),
            "workspace name of 64 characters": (
                yaml_document({"workspaces": {"a" * 64: {"path": "/a"}}}),
                "the name 'a{64}'. A name must have 1 to 63",
            ),
            "workspace name not a string": (
                b"workspaces: {1: {path: /a}}\n",
                "the name 1",
            ),
            "workspace not a mapping": (workspace("/a"), "workspace ws must be a mapping"),
            "workspace without path": (workspace({"upstreams": None}), "must have the keys: path"),
            "unknown key in workspace": (
                workspace({"path": "/a", "dind": True}),
                "workspace ws has unknown keys: 'dind'",
            ),
            "relative workspace path": (
                workspace({"path": "src/ws"}),
                "path of workspace ws must be an absolute path",
            ),
            "undefined upstream": (
                workspace({"path": "/a", "upstreams": ["gitlab"]}),
                "upstreams of workspace ws has an undefined name: 'gitlab'",
            ),
            "upstream list item": (
                workspace({"path": "/a", "upstreams": [["gitlab"]]}),
                r"upstreams of workspace ws has an undefined name: \['gitlab'\]",
            ),
            "grant upstreams not a list": (
                workspace({"path": "/a", "upstreams": "gitlab"}),
                "upstreams of workspace ws must be a list",
            ),
            "upstream twice": (
                FULL.replace(b"[rxkv, gitlab, backlog,", b"[rxkv, rxkv, backlog,"),
                "upstreams of workspace rx-devcontainer has the name 'rxkv' twice",
            ),
            "grant upstreams false": (
                workspace({"path": "/a", "upstreams": False}),
                "upstreams of workspace ws must be a list",
            ),
            "grant upstreams empty mapping": (
                workspace({"path": "/a", "upstreams": {}}),
                "upstreams of workspace ws must be a list",
            ),
            "ssh_agent": (
                workspace({"path": "/a", "ssh_agent": "zaku"}),
                "workspace ws has unknown keys: 'ssh_agent'",
            ),
            "same path twice": (
                yaml_document(
                    {
                        "flavors": _default_flavors_mapping(),
                        "workspaces": {"a": {"path": "/a"}, "b": {"path": "/a"}},
                    }
                ),
                "workspaces a and b have the same path",
            ),
            "inner workspace after the outer one": (
                yaml_document(
                    {
                        "flavors": _default_flavors_mapping(),
                        "workspaces": {"a": {"path": "/src/a"}, "b": {"path": "/src/a/x/b"}},
                    }
                ),
                "workspace b is inside workspace a",
            ),
            "inner workspace before the outer one": (
                yaml_document(
                    {
                        "flavors": _default_flavors_mapping(),
                        "workspaces": {"b": {"path": "/src/a/b"}, "a": {"path": "/src/a"}},
                    }
                ),
                "workspace b is inside workspace a",
            ),
            "unknown type": (
                upstream({"type": "basic", "url": "https://a", "secret": "/s"}),
                "^type of upstream gitlab must be one of: bearer, custom, cncf-distribution$",
            ),
            "type as a list": (
                upstream({"type": ["bearer"], "url": "https://a", "secret": "/s"}),
                "^type of upstream gitlab must be one of: bearer, custom, cncf-distribution$",
            ),
            "header of bearer": (
                upstream({"type": "bearer", "header": "X-Key", "url": "https://a", "secret": "/s"}),
                "header of upstream gitlab is allowed only with the type custom",
            ),
            "header of cncf-distribution": (
                upstream(
                    {
                        "type": "cncf-distribution",
                        "header": "X-Key",
                        "access": "intercept",
                        "url": "https://a",
                        "secret": "/s",
                    }
                ),
                "header of upstream gitlab is allowed only with the type custom",
            ),
            "cncf-distribution with access name": (
                upstream(
                    {
                        "type": "cncf-distribution",
                        "access": "name",
                        "url": "https://a",
                        "secret": "/s",
                    }
                ),
                "^upstream gitlab has the type cncf-distribution, so it must have access"
                " intercept$",
            ),
            "custom without header": (
                upstream({"type": "custom", "url": "https://a", "secret": "/s"}),
                "upstream gitlab has the type custom, so it must have the key header",
            ),
            "header of bearer as null": (
                upstream({"type": "bearer", "header": None, "url": "https://a", "secret": "/s"}),
                "header of upstream gitlab is allowed only with the type custom",
            ),
            "header not a string": (
                upstream(
                    {"type": "custom", "header": ["X-Key"], "url": "https://a", "secret": "/s"}
                ),
                "header of upstream gitlab must be a string",
            ),
            "header as null": (
                upstream({"type": "custom", "header": None, "url": "https://a", "secret": "/s"}),
                "header of upstream gitlab must be a string",
            ),
            "access as null": (
                upstream({"type": "bearer", "url": "https://a", "secret": "/s", "access": None}),
                "^access of upstream gitlab must be one of: intercept, name$",
            ),
            "unknown access": (
                upstream({"type": "bearer", "url": "https://a", "secret": "/s", "access": "mitm"}),
                "^access of upstream gitlab must be one of: intercept, name$",
            ),
            "read_only as null": (
                upstream({"type": "bearer", "url": "https://a", "secret": "/s", "read_only": None}),
                "read_only of upstream gitlab must be true or false",
            ),
            "read_only not a boolean": (
                upstream(
                    {"type": "bearer", "url": "https://a", "secret": "/s", "read_only": "yes"}
                ),
                "read_only of upstream gitlab must be true or false",
            ),
            "unknown key in upstream": (
                upstream(
                    {"type": "bearer", "url": "https://a", "secret": "/s", "methods": ["GET"]}
                ),
                "upstream gitlab has unknown keys: 'methods'",
            ),
            "URL not a string": (
                upstream({"type": "bearer", "url": ["https://a"], "secret": "/s"}),
                "url of upstream gitlab must be a string",
            ),
            "URL with a path": (
                upstream({"type": "bearer", "url": "https://a/api", "secret": "/s"}),
                "^url of upstream gitlab must have the form https://host\\[:port\\], with a"
                " lowercase host name and no path$",
            ),
            "callback site not a list": (
                yaml_document({"callback_sites": {"site": "https://a.example"}}),
                "callback_site site must be a list of origins",
            ),
            "origin over http": (callback_site_document("http://a.example"), origin_error),
            "origin with a path": (
                callback_site_document("https://a.example/login"),
                origin_error,
            ),
            "origin with a slash at the end": (
                callback_site_document("https://a.example/"),
                origin_error,
            ),
            "origin with a query": (
                callback_site_document("https://a.example?a=1"),
                origin_error,
            ),
            "origin with a user": (callback_site_document("https://me@a.example"), origin_error),
            "origin with the port 443": (
                callback_site_document("https://a.example:443"),
                origin_error,
            ),
            "origin with an invalid port": (
                callback_site_document("https://a.example:x"),
                origin_error,
            ),
            "origin in capitals": (callback_site_document("https://A.example"), origin_error),
            "origin without a host": (callback_site_document("https://"), origin_error),
            "origin not a string": (callback_site_document(["https://a.example"]), origin_error),
            "undefined callback site": (
                workspace({"path": "/a", "callback_sites": ["claude-code"]}),
                "callback_sites of workspace ws has an undefined name: 'claude-code'",
            ),
            "callback site twice": (
                FULL.replace(b"[claude-code, intranet]", b"[intranet, intranet]"),
                "callback_sites of workspace rx-devcontainer has the name 'intranet' twice",
            ),
            "grant callback sites not a list": (
                workspace({"path": "/a", "callback_sites": "claude-code"}),
                "callback_sites of workspace ws must be a list",
            ),
            "upstream without secret": (
                upstream({"type": "bearer", "url": "https://a"}),
                "must have the keys: secret",
            ),
        }
        for label, (data, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                parse_trust(data, unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY)


class FindGrantTest(TempDirTest):
    def trust(self, path):
        data = yaml_document(
            {"flavors": _default_flavors_mapping(), "workspaces": {"ws": {"path": str(path)}}}
        )
        return parse_trust(data, unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY)

    def test_returns_the_grant_of_the_registered_path(self):
        root = self.base / "src" / "dir-name"
        root.mkdir(parents=True)
        grant = self.trust(root).find_grant(str(root))
        self.assertEqual(grant.name, "ws")
        (self.base / "link").symlink_to(root)
        self.assertEqual(self.trust(root).find_grant(str(self.base / "link")).name, "ws")

    def test_rejects_other_directories(self):
        registered = self.base / "src" / "ws"
        registered.mkdir(parents=True)
        other = self.base / "copy" / "ws"
        other.mkdir(parents=True)
        with self.assertRaisesRegex(CommandError, "is not the path of a workspace"):
            self.trust(registered).find_grant(str(other))

    def test_rejects_a_registered_path_through_a_link(self):
        root = self.base / "real"
        root.mkdir()
        (self.base / "link").symlink_to(root)
        with self.assertRaisesRegex(
            CommandError, f"must not contain a symbolic link. Register {str(root)!r} instead"
        ):
            self.trust(self.base / "link").find_grant(str(root))

    def test_rejects_a_missing_directory(self):
        missing = self.base / "missing"
        with self.assertRaisesRegex(CommandError, "is not a directory"):
            self.trust(missing).find_grant(str(missing))


class CheckThatEachWorkspaceIsApartFromTest(TempDirTest):
    def setUp(self):
        super().setUp()
        self.trust = parse_trust(
            yaml_document(
                {
                    "flavors": _default_flavors_mapping(),
                    "workspaces": {
                        "a": {"path": str(self.base / "a")},
                        "b": {"path": str(self.base / "b")},
                    },
                }
            ),
            unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
        )

    def test_accepts_a_directory_beside_each_workspace(self):
        self.trust.check_that_each_workspace_is_apart_from(self.base / "profiles")

    def test_rejects_a_directory_that_overlaps_a_workspace(self):
        cases = {
            "b holds": self.base / "b" / "profiles",
            "b is": self.base / "b",
            "a is inside": self.base,
        }
        for workspace_and_relation, directory in cases.items():
            with (
                self.subTest(workspace_and_relation),
                self.assertRaisesRegex(
                    CommandError,
                    f"^the directory of workspace {workspace_and_relation} '{directory}', and",
                ),
            ):
                self.trust.check_that_each_workspace_is_apart_from(directory)

    def test_rejects_a_link_to_a_directory_that_overlaps_a_workspace(self):
        (self.base / "b").mkdir()
        link = self.base / "link"
        link.symlink_to(self.base / "b")
        with self.assertRaisesRegex(CommandError, f"workspace b holds '{self.base}/b/profiles'"):
            self.trust.check_that_each_workspace_is_apart_from(link / "profiles")

    def test_rejects_a_path_that_reaches_a_workspace_through_a_parent_entry(self):
        with self.assertRaisesRegex(CommandError, f"workspace b holds '{self.base}/b/profiles'"):
            self.trust.check_that_each_workspace_is_apart_from(
                self.base / "other" / ".." / "b" / "profiles"
            )

    def test_accepts_a_link_beside_each_workspace_to_a_directory_beside_each_workspace(self):
        link = self.base / "link"
        link.symlink_to("profiles")
        self.trust.check_that_each_workspace_is_apart_from(link)

    def test_rejects_a_path_that_leads_through_a_workspace(self):
        (self.base / "b" / "sub").mkdir(parents=True)
        (self.base / "b" / "link").symlink_to(self.base / "profiles")
        (self.base / "outer").symlink_to(self.base / "b" / "link")
        cases = {
            "a link in the workspace": self.base / "b" / "link",
            "a link to a link in the workspace": self.base / "outer",
            "a parent of an entry of the workspace": self.base / "b" / "sub" / ".." / ".." / "x",
        }
        for case, path in cases.items():
            with (
                self.subTest(case),
                self.assertRaisesRegex(
                    CommandError,
                    f"^'{path}' leads through '{self.base}/b' in the directory of workspace b,",
                ),
            ):
                self.trust.check_that_each_workspace_is_apart_from(path)

    def test_rejects_a_path_that_is_not_absolute(self):
        with self.assertRaisesRegex(CommandError, "^'profiles' must be an absolute path$"):
            self.trust.check_that_each_workspace_is_apart_from(Path("profiles"))

    def test_rejects_a_path_with_an_entry_that_cannot_be_read(self):
        longest_name_length = os.pathconf(self.base, "PC_NAME_MAX")
        entry = self.base / ("n" * (longest_name_length + 1))
        with self.assertRaisesRegex(CommandError, f"^cannot read '{entry}': "):
            self.trust.check_that_each_workspace_is_apart_from(entry / "profiles")

    def test_rejects_a_link_that_leads_to_itself(self):
        link = self.base / "link"
        link.symlink_to(link)
        with self.assertRaisesRegex(CommandError, "leads through more than 40 symbolic links"):
            self.trust.check_that_each_workspace_is_apart_from(link)


class ReadSecretTest(TempDirTest):
    def upstream(self, path):
        return Upstream(
            name="gitlab", type=BearerType(), url=UpstreamUrl.parse("https://a"), secret_path=path
        )

    def test_reads_1_line(self):
        for data in (b"glpat-x\n", b"glpat-x"):
            with self.subTest(data):
                path = self.write(data, name="secret", mode=0o600)
                self.assertEqual(self.upstream(path).read_secret(), "glpat-x")

    def test_rejects_invalid_secrets(self):
        cases = {
            "readable by the group": (b"x\n", 0o640, "must not have the mode bits 0077"),
            "empty": (b"", 0o600, "must hold 1 line"),
            "2 lines": (b"x\ny\n", 0o600, "must hold 1 line"),
            "only a newline": (b"\n", 0o600, "must hold 1 line"),
            "not UTF-8": (b"\xff\n", 0o600, "is not UTF-8"),
            "too large": (b"x" * (4 * 1024 + 1), 0o600, "larger than 4096 bytes"),
        }
        for label, (data, mode, message) in cases.items():
            path = self.write(data, name="secret", mode=mode)
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                self.upstream(path).read_secret()

    def test_rejects_a_secret_of_another_user(self):
        path = self.write(b"x\n", name="secret", mode=0o600)
        with (
            mock.patch("os.getuid", return_value=os.getuid() + 1),
            self.assertRaisesRegex(CommandError, "must be owned by the current user"),
        ):
            self.upstream(path).read_secret()

    def test_rejects_files_that_are_not_regular(self):
        fifo = self.base / "fifo"
        os.mkfifo(fifo, 0o600)
        for label, path in (("directory", self.base), ("FIFO", fifo)):
            with (
                self.subTest(label),
                self.assertRaisesRegex(CommandError, "must be a regular file"),
            ):
                self.upstream(path).read_secret()


class ScopeToFlavorTest(unittest.TestCase):
    def setUp(self):
        self.registry = UnscopedFeatureRegistry(feature_factories=[_CheckedApp], integrations=[])

    def test_scopes_the_feature_to_each_flavor_with_the_global_configuration(self):
        parse_trust(
            yaml_document(
                {
                    "configurations": {"checked-app": "global"},
                    "flavors": {
                        "used": {"app": "checked-app", "configurations": {"checked-app": "used"}},
                        "unused": {
                            "app": "checked-app",
                            "configurations": {"checked-app": "unused"},
                        },
                        "unconfigured": {"app": "checked-app"},
                    },
                    "workspaces": {"ws": {"path": "/a", "flavor": "used"}},
                }
            ),
            unscoped_feature_registry=self.registry,
        )
        self.assertEqual(
            self.registry["checked-app"].checks,
            [
                ("flavors.used.configurations.checked-app", "used", "global"),
                ("flavors.unused.configurations.checked-app", "unused", "global"),
                ("flavors.unconfigured.configurations.checked-app", {}, "global"),
            ],
        )

    def test_gives_an_empty_mapping_without_a_global_configuration(self):
        parse_trust(
            yaml_document(
                {"flavors": {"f": {"app": "checked-app", "configurations": {"checked-app": "a"}}}}
            ),
            unscoped_feature_registry=self.registry,
        )
        self.assertEqual(
            self.registry["checked-app"].checks,
            [("flavors.f.configurations.checked-app", "a", {})],
        )

    def test_an_error_of_the_feature_names_the_configuration_in_the_flavor(self):
        with self.assertRaisesRegex(
            CommandError, r"^flavors\.f\.configurations\.checked-app is bad$"
        ):
            parse_trust(
                yaml_document(
                    {
                        "flavors": {
                            "f": {"app": "checked-app", "configurations": {"checked-app": "bad"}}
                        }
                    }
                ),
                unscoped_feature_registry=self.registry,
            )


class LoadTrustTest(TempDirTest):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.base / "config")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_loads_the_file_of_the_user(self):
        self.write(
            yaml_document({"configurations": {"claude": {"config_dir": "/c"}}}),
            name="config/normalbox/trust.yaml",
            mode=0o644,
        )
        claude = load_trust(BUILTIN_UNSCOPED_REGISTRY).global_scoped_feature_registry["claude"]
        self.assertEqual(claude.configuration.config_dir, Path("/c"))

    def test_rejects_a_file_of_another_user(self):
        self.write(yaml_document({}), name="config/normalbox/trust.yaml", mode=0o644)
        # A test cannot create a file of another user without privileges, so
        # the current user takes another uid instead.
        with (
            mock.patch("os.getuid", return_value=os.getuid() + 1),
            self.assertRaisesRegex(CommandError, "must be owned by the current user"),
        ):
            load_trust(BUILTIN_UNSCOPED_REGISTRY)

    def test_rejects_a_file_that_others_can_write(self):
        for mode in (0o664, 0o646):
            self.write(yaml_document({}), name="config/normalbox/trust.yaml", mode=mode)
            with self.subTest(oct(mode)), self.assertRaisesRegex(CommandError, "mode bits 0022"):
                load_trust(BUILTIN_UNSCOPED_REGISTRY)

    def test_size_limit_is_64_kib(self):
        self.write(b"#" * (64 * 1024), name="config/normalbox/trust.yaml", mode=0o644)
        self.assertEqual(load_trust(BUILTIN_UNSCOPED_REGISTRY).workspaces, {})
        self.write(b"#" * (64 * 1024 + 1), name="config/normalbox/trust.yaml", mode=0o644)
        with self.assertRaisesRegex(CommandError, "larger than 65536 bytes"):
            load_trust(BUILTIN_UNSCOPED_REGISTRY)

    def test_reports_a_missing_file(self):
        with self.assertRaisesRegex(CommandError, "cannot open"):
            load_trust(BUILTIN_UNSCOPED_REGISTRY)

    def write_trust_with_workspace(
        self,
        *,
        workspace_path=None,
        upstream_secret=None,
        configurations=None,
        name="config/normalbox/trust.yaml",
    ):
        workspace = {"path": str(workspace_path or self.base / "ws")}
        document = {
            "configurations": configurations or {},
            "flavors": _default_flavors_mapping(),
            "workspaces": {"ws": workspace},
        }
        if upstream_secret is not None:
            document["upstreams"] = {
                "rxkv": {
                    "type": "bearer",
                    "url": "https://rxkv.example.com",
                    "secret": str(upstream_secret),
                }
            }
            workspace["upstreams"] = ["rxkv"]
        self.write(yaml_document(document), name=name, mode=0o644)

    def test_accepts_a_workspace_that_holds_no_path_that_the_tools_rely_on(self):
        self.write_trust_with_workspace(upstream_secret=self.base / "secret")
        self.assertEqual(load_trust(BUILTIN_UNSCOPED_REGISTRY).workspaces.keys(), {"ws"})

    def test_rejects_a_workspace_that_holds_a_directory_of_the_tools(self):
        self.write_trust_with_workspace()
        for variable in ("XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR"):
            home = self.base / "ws" / variable
            with (
                self.subTest(variable),
                mock.patch.dict(os.environ, {variable: str(home)}),
                self.assertRaisesRegex(CommandError, f"workspace ws holds '{home}/normalbox'"),
            ):
                load_trust(BUILTIN_UNSCOPED_REGISTRY)

    def test_rejects_a_workspace_that_holds_trust_yaml(self):
        self.write_trust_with_workspace(name="ws/config/normalbox/trust.yaml")
        home = self.base / "ws" / "config"
        with (
            mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(home)}),
            self.assertRaisesRegex(CommandError, f"workspace ws holds '{home}/normalbox'"),
        ):
            load_trust(BUILTIN_UNSCOPED_REGISTRY)

    def test_rejects_a_workspace_that_holds_the_target_of_trust_yaml(self):
        self.write_trust_with_workspace(name="ws/trust.yaml")
        (self.base / "config" / "normalbox").mkdir(parents=True)
        (self.base / "config" / "normalbox" / "trust.yaml").symlink_to(
            self.base / "ws" / "trust.yaml"
        )
        target = self.base / "ws" / "trust.yaml"
        with self.assertRaisesRegex(CommandError, f"workspace ws holds '{target}'"):
            load_trust(BUILTIN_UNSCOPED_REGISTRY)

    def test_rejects_a_workspace_that_holds_the_target_of_the_instructions_of_claude(self):
        config_dir = self.base / "claude"
        self.write_trust_with_workspace(configurations={"claude": {"config_dir": str(config_dir)}})
        config_dir.mkdir()
        (config_dir / "CLAUDE.md").symlink_to(self.base / "ws" / "CLAUDE.md")
        target = self.base / "ws" / "CLAUDE.md"
        with self.assertRaisesRegex(CommandError, f"workspace ws holds '{target}'"):
            load_trust(BUILTIN_UNSCOPED_REGISTRY)

    def test_rejects_a_workspace_that_holds_the_running_tools(self):
        self.write_trust_with_workspace()
        tools = self.base / "ws" / "src" / "hosttools"
        with (
            mock.patch("normalbox.trust.HOSTTOOLS_ROOT", tools),
            self.assertRaisesRegex(CommandError, f"workspace ws holds '{tools}'"),
        ):
            load_trust(BUILTIN_UNSCOPED_REGISTRY)

    def test_rejects_a_workspace_that_holds_the_secret_of_an_upstream(self):
        secret = self.base / "ws" / "secret"
        self.write_trust_with_workspace(upstream_secret=secret)
        with self.assertRaisesRegex(CommandError, f"workspace ws holds '{secret}'"):
            load_trust(BUILTIN_UNSCOPED_REGISTRY)

    def test_rejects_a_workspace_that_holds_a_path_of_the_configuration_of_a_feature(self):
        path = self.base / "ws" / "inside"
        outside = str(self.base / "outside")
        cases = {
            "config_dir of claude": {"claude": {"config_dir": str(path)}},
            "root of dind": {"dind": {"root": str(path), "command": ["dockerbot-dind"]}},
            "agent of ssh": {"ssh": {"agents": {"work": outside, "home": str(path)}}},
        }
        for case, configurations in cases.items():
            self.write_trust_with_workspace(configurations=configurations)
            with (
                self.subTest(case),
                self.assertRaisesRegex(CommandError, f"workspace ws holds '{path}'"),
            ):
                load_trust(BUILTIN_UNSCOPED_REGISTRY)

    def test_accepts_a_workspace_beside_the_paths_of_the_configurations_of_the_features(self):
        outside = str(self.base / "outside")
        self.write_trust_with_workspace(
            configurations={
                "claude": {"config_dir": outside},
                "dind": {"root": outside, "command": ["dockerbot-dind"]},
                "ssh": {"agents": {"work": outside}},
            }
        )
        self.assertEqual(load_trust(BUILTIN_UNSCOPED_REGISTRY).workspaces.keys(), {"ws"})

    def test_rejects_a_workspace_inside_a_directory_of_the_tools(self):
        state_dir = self.base / "state" / "normalbox"
        self.write_trust_with_workspace(workspace_path=state_dir / "other")
        with (
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.base / "state")}),
            self.assertRaisesRegex(CommandError, f"workspace ws is inside '{state_dir}'"),
        ):
            load_trust(BUILTIN_UNSCOPED_REGISTRY)

    def test_rejects_a_workspace_inside_a_directory_of_the_configuration_of_a_feature(self):
        root = self.base / "dind"
        self.write_trust_with_workspace(
            workspace_path=root / "other",
            configurations={"dind": {"root": str(root), "command": ["dockerbot-dind"]}},
        )
        with self.assertRaisesRegex(CommandError, f"workspace ws is inside '{root}'"):
            load_trust(BUILTIN_UNSCOPED_REGISTRY)

    def test_rejects_a_workspace_that_holds_the_target_of_a_link(self):
        self.write_trust_with_workspace()
        (self.base / "ws").mkdir()
        link = self.base / "state"
        link.symlink_to(self.base / "ws")
        with (
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(link)}),
            self.assertRaisesRegex(CommandError, f"workspace ws holds '{self.base}/ws/normalbox'"),
        ):
            load_trust(BUILTIN_UNSCOPED_REGISTRY)


class UpstreamUrlTest(unittest.TestCase):
    def test_parses_the_host_and_the_port(self):
        cases = {
            "https://gitlab.example.com": UpstreamUrl(HostName("gitlab.example.com"), 443),
            "https://gitlab.example.com:443": UpstreamUrl(HostName("gitlab.example.com"), 443),
            "https://gitlab.example.com:65535": UpstreamUrl(HostName("gitlab.example.com"), 65535),
            "https://internal": UpstreamUrl(HostName("internal"), 443),
        }
        for text, url in cases.items():
            with self.subTest(text):
                self.assertEqual(UpstreamUrl.parse(text), url)

    def test_writes_the_port_only_when_it_is_not_443(self):
        self.assertEqual(str(UpstreamUrl.parse("https://a.example:443")), "https://a.example")
        self.assertEqual(str(UpstreamUrl.parse("https://a.example:8443")), "https://a.example:8443")

    def test_rejects_a_url_that_is_not_https_host_and_port(self):
        for text in (
            "http://gitlab.example.com",
            "https://gitlab.example.com/",
            "https://gitlab.example.com/api",
            "https://GitLab.example.com",
            "https://gitlab.example.com:",
            "https://gitlab.example.com:0",
            "https://gitlab.example.com:65536",
            "https://gitlab.example.com:443:1",
            "https://user@gitlab.example.com",
            "https://gitlab.example.com;",
            "https://gitlab.example.com\n",
            "https://-gitlab.example.com",
            "https://gitlab..example.com",
        ):
            with self.subTest(text), self.assertRaises(ValueError):
                UpstreamUrl.parse(text)


if __name__ == "__main__":
    unittest.main()
