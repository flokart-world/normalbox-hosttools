import json
import os
import socket
import tempfile
import unittest
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from unittest import mock

from normalbox import HOSTTOOLS_ROOT
from normalbox.builtin_registry import BUILTIN_UNSCOPED_REGISTRY
from normalbox.compose import (
    RESERVED_ENV_NAMES,
    ProjectPlan,
    build_plan_draft,
    remove_plan_files,
    write_plan,
)
from normalbox.credential_proxy.certificates import CertificateAndKey, SiteCredentialSet
from normalbox.docker_client import DockerClient
from normalbox.entry_names import ENTRY_NAME_RE
from normalbox.errors import CommandError
from normalbox.features.base import (
    BindMount,
    ContainerContribution,
    ContainerRecipe,
    EnvHandle,
    FlavorScopedFeature,
    GlobalScopedFeature,
    NameEffect,
    UnscopedFeature,
    UnscopedFeatureRegistry,
    Worker,
    WorkspaceVolumeMount,
)
from normalbox.features.claude import ClaudeUnscopedFeature
from normalbox.features.vscode.feature import VscodeUnscopedFeature
from normalbox.guest_config import GuestConfig, UpstreamProxyToken, WorkspaceProxyToken
from normalbox.host_name import HostName
from normalbox.integrations.claude_vscode import ClaudeVscodeIntegration
from normalbox.realm import Realm
from normalbox.seccomp import build_box_profile
from normalbox.trust import BearerType, Trust, Upstream, UpstreamAccess, UpstreamUrl
from normalbox.workspace import Workspace
from tests.app_fixtures import FakeApp
from tests.docker_client_fixtures import TEST_DOCKER_CLIENT
from tests.flavor_fixtures import VSCODE_ONLY_FLAVOR
from tests.grant_fixtures import make_grant
from tests.trust_fixtures import BUILTIN_TRUST, scope_registry_globally
from tests.workspace_dependency_set_fixtures import (
    CLAUDE_DEPENDENCY_SET,
    VSCODE_ONLY_DEPENDENCY_SET,
    claude_dependency_set,
    dind_config,
    dind_dependency_set,
    select_dependency_set,
)

BUILTIN_ENV_NAMES = frozenset(
    entry.env_name for entry in BUILTIN_UNSCOPED_REGISTRY.env_ledger.values()
)
APP = FakeApp()
WARN = mock.Mock()
_NETWORK_HOLDER_IMAGE_ID = "sha256:" + "5" * 64
_APP_GATEWAY_PROXY_IMAGE_ID = "sha256:" + "6" * 64
_ALL_SERVICES = frozenset(
    {
        "reserved_app-gateway-proxy",
        "reserved_box",
        "reserved_credential-proxy",
        "reserved_network-holder",
    }
)


FAKE_HOST_DIRECTORY = Path("/host/fake")


@dataclass(frozen=True, kw_only=True)
class FakeWorker(Worker):
    directory: Path
    docker_client: DockerClient
    warn: Callable[[str], None]

    def __enter__(self):
        raise NotImplementedError

    def __exit__(self, *exception_details):
        raise NotImplementedError


def _fake_contribution(*, spec, env_handle):
    return ContainerContribution(
        env={env_handle: f"{spec.container_root} {spec.container_home}"},
        mounts=(
            WorkspaceVolumeMount(name="fake", target=f"{spec.container_home}/.fake"),
            BindMount(source=FAKE_HOST_DIRECTORY, target="/fake", read_only=True),
        ),
        host_directories=(FAKE_HOST_DIRECTORY,),
        workers=(
            FakeWorker(
                directory=spec.runtime_dir, docker_client=spec.docker_client, warn=spec.warn
            ),
        ),
        warnings=("fake.conf is not shared",),
    )


class FakeContainerRecipe(ContainerRecipe):
    def __init__(self, *, make_contribution, env_handle):
        self.make_contribution = make_contribution
        self.env_handle = env_handle

    def contribute(self, spec):
        return self.make_contribution(spec=spec, env_handle=self.env_handle)


@dataclass(frozen=True, kw_only=True)
class FakeFlavorScopedFeature(FlavorScopedFeature):
    make_contribution: Callable[..., ContainerContribution]
    env_handle: EnvHandle

    def container_recipe(self):
        return FakeContainerRecipe(
            make_contribution=self.make_contribution, env_handle=self.env_handle
        )


@dataclass(frozen=True, kw_only=True)
class FakeGlobalScopedFeature(GlobalScopedFeature):
    make_contribution: Callable[..., ContainerContribution]
    env_handle: EnvHandle

    def paths_that_no_workspace_may_overlap(self):
        return ()

    def scope_to_flavor(self, *, config, context):
        return FakeFlavorScopedFeature(
            global_scoped_feature=self,
            make_contribution=self.make_contribution,
            env_handle=self.env_handle,
        )


class FakeUnscopedFeature(UnscopedFeature):
    name = "fake"
    name_effects_by_realm = MappingProxyType(dict.fromkeys(Realm, NameEffect.ENABLES))

    def __init__(self, reservation, *, make_contribution=_fake_contribution, env_name="FAKE_VAR"):
        self.make_contribution = make_contribution
        self.env_handle = reservation.reserve(env_name)

    def scope_globally(self, *, config, context):
        return FakeGlobalScopedFeature(
            unscoped_feature=self,
            make_contribution=self.make_contribution,
            env_handle=self.env_handle,
        )


class FakeNginxImageSelection:
    def __init__(self, image):
        self.image = image
        self.call_count = 0

    def __call__(self):
        self.call_count += 1
        return self.image


class BuildPlanTest(unittest.TestCase):
    def upstream(self, name):
        path = self.base / f"{name}-secret"
        path.write_text(f"{name}-value\n")
        os.chmod(path, 0o600)
        return Upstream(
            name=name,
            type=BearerType(),
            url=UpstreamUrl.parse(f"https://{name}.example.com"),
            secret_path=path,
        )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / "ws"
        self.root.mkdir()
        patcher = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.base / "run")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.upstreams = {name: self.upstream(name) for name in ("gitlab", "rxkv")}
        self.select_nginx_image = FakeNginxImageSelection("nginx:alpine@sha256:" + "d" * 64)

    def workspace(self, **grant):
        return Workspace(make_grant(name="ws", path=self.root, **grant))

    def draft(
        self,
        *,
        config=None,
        workspace_dependency_set=VSCODE_ONLY_DEPENDENCY_SET,
        unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
        ws=None,
    ):
        return build_plan_draft(
            ws=ws or self.workspace(),
            config=config or GuestConfig(),
            workspace_dependency_set=workspace_dependency_set,
            app=APP,
            trust=Trust(
                global_scoped_feature_registry=scope_registry_globally(unscoped_feature_registry),
            ),
            docker_client=TEST_DOCKER_CLIENT,
            warn=WARN,
        )

    def finish(self, draft, *, select_nginx_image=None):
        return draft.finish(
            select_nginx_image=select_nginx_image or self.select_nginx_image,
            network_holder_image_id=_NETWORK_HOLDER_IMAGE_ID,
            app_gateway_proxy_image_id=_APP_GATEWAY_PROXY_IMAGE_ID,
        )

    def build(self, config=None, **draft_options):
        return self.finish(self.draft(config=config, **draft_options))

    def test_box_runs_the_image_of_the_workspace_as_the_user(self):
        box = self.build(GuestConfig(user="dev")).document["services"]["reserved_box"]
        self.assertEqual(box["image"], "normalbox-workspace-ws")
        self.assertEqual(box["user"], "dev")
        self.assertEqual(box["working_dir"], "/workspaces/ws")
        self.assertIs(box["init"], True)

    def test_box_is_no_sidecar_of_a_project_that_its_image_names(self):
        box = self.build().document["services"]["reserved_box"]
        self.assertEqual(box["labels"], {"world.flokart.normalbox.project": ""})

    def test_timezone_of_the_host_is_shared_when_it_exists(self):
        timezone = self.base / "timezone"
        mount = {
            "type": "bind",
            "source": str(timezone),
            "target": str(timezone),
            "read_only": True,
        }
        with mock.patch("normalbox.compose._TIMEZONE_FILE", str(timezone)):
            self.assertNotIn(mount, self.build().document["services"]["reserved_box"]["volumes"])
            timezone.write_text("Asia/Tokyo\n")
            self.assertIn(mount, self.build().document["services"]["reserved_box"]["volumes"])

    def test_no_service_publishes_a_port(self):
        # The relay of the app gateway reaches its proxy at the address of
        # the proxy, and the proxy reaches the app at the address of the box.
        config = GuestConfig(upstreams=("rxkv",))
        plan = self.build(config, ws=self.workspace(upstreams=self.upstreams))
        self.assertEqual(plan.document["services"].keys(), _ALL_SERVICES)
        for service in plan.document["services"].values():
            self.assertNotIn("ports", service)

    def test_box_has_a_new_tmp_at_each_start(self):
        box = self.build().document["services"]["reserved_box"]
        self.assertEqual(box["tmpfs"], ["/tmp:size=2g,mode=1777,exec"])

    def test_box_runs_in_the_network_namespace_of_the_network_holder(self):
        box = self.build().document["services"]["reserved_box"]
        self.assertEqual(box["network_mode"], "service:reserved_network-holder")
        self.assertEqual(box["depends_on"], ["reserved_network-holder"])

    def test_the_network_holder_only_sleeps_without_privileges(self):
        holder = self.build().document["services"]["reserved_network-holder"]
        self.assertEqual(
            holder,
            {
                "image": _NETWORK_HOLDER_IMAGE_ID,
                "command": ["sleep", "inf"],
                "init": True,
                "user": "65534:65534",
                "runtime": "runc",
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges"],
                "read_only": True,
                "sysctls": {"net.ipv4.ip_local_port_range": "20000 29999"},
                "networks": {"default": {"aliases": ["ws.localhost"]}},
            },
        )

    def test_the_proxy_of_the_app_gateway_runs_squid_without_privileges(self):
        proxy = self.build().document["services"]["reserved_app-gateway-proxy"]
        self.assertEqual(
            proxy,
            {
                "image": _APP_GATEWAY_PROXY_IMAGE_ID,
                "command": ["squid", "-N", "-f", "/etc/normalbox/squid.conf"],
                "user": "65534:65534",
                "runtime": "runc",
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges"],
                "read_only": True,
                "ulimits": {"nofile": 4096},
            },
        )

    def test_box_has_no_extra_privileges(self):
        box = self.build().document["services"]["reserved_box"]
        for key in ("privileged", "cap_add", "devices", "sysctls", "pid", "ipc"):
            with self.subTest(key):
                self.assertNotIn(key, box)

    def test_box_can_neither_open_a_packet_socket_nor_write_to_the_audit_system(self):
        box = self.build().document["services"]["reserved_box"]
        self.assertEqual(box["cap_drop"], ["NET_RAW", "AUDIT_WRITE"])

    def test_each_service_runs_with_runc(self):
        config = GuestConfig(upstreams=("rxkv",))
        plan = self.build(config, ws=self.workspace(upstreams=self.upstreams))
        services = plan.document["services"]
        self.assertEqual(services.keys(), _ALL_SERVICES)
        for name, service in services.items():
            with self.subTest(name):
                self.assertEqual(service["runtime"], "runc")

    def test_box_runs_with_the_seccomp_profile(self):
        plan = self.build()
        box = plan.document["services"]["reserved_box"]
        profile_path = self.base / "run" / "normalbox" / "ws" / "seccomp.json"
        self.assertEqual(box["security_opt"], [f"seccomp={profile_path}"])
        self.assertEqual(plan.seccomp_profile, build_box_profile())

    def test_box_mounts_the_token_read_only(self):
        box = self.build().document["services"]["reserved_box"]
        self.assertIn(
            {
                "type": "bind",
                "source": str(self.base / "run" / "normalbox" / "ws" / "token"),
                "target": "/run/normalbox/token",
                "read_only": True,
            },
            box["volumes"],
        )

    def test_state_of_vscode_and_of_claude_code_is_kept_in_named_volumes(self):
        document = self.build(workspace_dependency_set=CLAUDE_DEPENDENCY_SET).document
        names = [
            "normalbox-ws_feature_claude_dotclaude",
            "normalbox-ws_feature_vscode_cli",
            "normalbox-ws_feature_vscode_server",
        ]
        self.assertEqual(document["volumes"], {name: {"name": name} for name in names})
        volumes = document["services"]["reserved_box"]["volumes"]
        targets = {
            mount["source"]: mount["target"] for mount in volumes if mount["type"] == "volume"
        }
        self.assertEqual(
            targets,
            {
                "normalbox-ws_feature_claude_dotclaude": "/home/vscode/.claude",
                "normalbox-ws_feature_vscode_cli": "/home/vscode/.vscode/cli",
                "normalbox-ws_feature_vscode_server": "/home/vscode/.vscode-server",
            },
        )
        environment = document["services"]["reserved_box"]["environment"]
        self.assertEqual(environment["CLAUDE_CONFIG_DIR"], "/home/vscode/.claude")

    def test_a_run_without_claude_has_no_volume_and_no_mount_of_claude_code(self):
        claude_config_dir = self.base / "claude"
        claude_config_dir.mkdir()
        (claude_config_dir / "CLAUDE.md").write_text("x")
        plan = self.build(
            workspace_dependency_set=select_dependency_set(
                BUILTIN_UNSCOPED_REGISTRY,
                feature_names={"vscode"},
                configs={"claude": {"config_dir": str(claude_config_dir)}},
            )
        )
        self.assertEqual(
            set(plan.document["volumes"]),
            {"normalbox-ws_feature_vscode_cli", "normalbox-ws_feature_vscode_server"},
        )
        box = plan.document["services"]["reserved_box"]
        targets = [mount["target"] for mount in box["volumes"]]
        self.assertFalse(any(target.startswith("/home/vscode/.claude") for target in targets))
        self.assertNotIn("CLAUDE_CONFIG_DIR", box["environment"])
        self.assertEqual(plan.host_directories, ())

    def test_box_mounts_the_workspace(self):
        box = self.build().document["services"]["reserved_box"]
        self.assertIn(
            {"type": "bind", "source": str(self.root), "target": "/workspaces/ws"}, box["volumes"]
        )

    def test_the_plan_lists_each_path_of_the_host_that_the_box_can_write(self):
        claude_config_dir = self.base / "claude"
        claude_config_dir.mkdir()
        (claude_config_dir / "CLAUDE.md").write_text("x")
        cases = {
            "no feature": (None, [self.root]),
            "claude": (
                claude_dependency_set(claude_config_dir),
                [self.root, claude_config_dir / "projects/-workspaces-ws"],
            ),
            # The worker of the feature checks the directory of the DinD.
            "dind": (dind_dependency_set(self.base / "dockerbot"), [self.root]),
        }
        for label, (dependency_set, expected) in cases.items():
            with self.subTest(label):
                options = (
                    {} if dependency_set is None else {"workspace_dependency_set": dependency_set}
                )
                plan = self.build(**options)
                self.assertEqual(list(plan.writable_bind_sources), expected)

    def test_no_credential_proxy_runs_without_upstreams(self):
        plan = self.build()
        self.assertNotIn("reserved_credential-proxy", plan.document["services"])
        self.assertIsNone(plan.credential_proxy_config)
        self.assertEqual(self.select_nginx_image.call_count, 0)

    def test_callback_sites_select_no_image_of_nginx(self):
        self.build(ws=self.workspace(callback_origins=frozenset({"https://a.example"})))
        self.assertEqual(self.select_nginx_image.call_count, 0)

    def test_missing_config_dir_of_claude_warns_of_the_files_of_claude_code(self):
        warnings = self.build(workspace_dependency_set=CLAUDE_DEPENDENCY_SET).warnings
        self.assertIn(
            "feature claude has no config_dir in the global scope, so CLAUDE.md and projects of"
            " Claude Code are not shared",
            warnings,
        )

    def test_config_env_reaches_the_box(self):
        plan = self.build(GuestConfig(env={"A": "1"}))
        env = plan.document["services"]["reserved_box"]["environment"]
        self.assertEqual(env["A"], "1")
        self.assertEqual(env["NORMALBOX_WORKSPACE"], "/workspaces/ws")
        self.assertEqual(env["NORMALBOX_WORKSPACE_DIR"], "/workspaces/ws")

    def test_box_installs_the_extensions_of_the_integrations_and_of_the_flavor(self):
        workspace_dependency_set = select_dependency_set(
            BUILTIN_UNSCOPED_REGISTRY,
            feature_names=CLAUDE_DEPENDENCY_SET.feature_names,
            flavor_configs={
                "vscode": {"features": ["claude"], "extensions": ["rust-lang.rust-analyzer"]}
            },
            integrations=(ClaudeVscodeIntegration(),),
        )
        box = self.build(workspace_dependency_set=workspace_dependency_set).document["services"][
            "reserved_box"
        ]
        self.assertEqual(
            box["environment"]["NORMALBOX_VSCODE_EXTENSIONS"],
            "anthropic.claude-code rust-lang.rust-analyzer",
        )

    def test_box_installs_no_extension_without_one_in_the_features_or_the_flavor(self):
        box = self.build().document["services"]["reserved_box"]
        self.assertEqual(box["environment"]["NORMALBOX_VSCODE_EXTENSIONS"], "")

    def test_box_listens_on_the_port_that_the_app_gateway_connects_to(self):
        box = self.build().document["services"]["reserved_box"]
        self.assertEqual(box["environment"]["NORMALBOX_APP_PORT"], "8000")

    def test_rejects_env_that_sets_a_name_of_the_host_tools_or_of_a_feature(self):
        # The run has no claude, but claude can set its name in another run.
        for name in sorted(RESERVED_ENV_NAMES | BUILTIN_ENV_NAMES):
            with (
                self.subTest(name),
                self.assertRaisesRegex(CommandError, f"must not set .*: {name}"),
            ):
                self.build(GuestConfig(env={name: "x"}))

    def test_reserved_names_cover_every_name_that_the_compose_file_sets(self):
        agent = self.base / "agent.sock"
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(os.fspath(agent))
            plan = self.build(
                workspace_dependency_set=select_dependency_set(
                    BUILTIN_UNSCOPED_REGISTRY,
                    feature_names=BUILTIN_UNSCOPED_REGISTRY,
                    configs={
                        "dind": dind_config(self.base / "dockerbot"),
                        "gpu": {"devices": ["nvidia.com/gpu=all"]},
                        "ssh": {"agents": {"ai": str(agent)}},
                    },
                    flavor_configs={"ssh": {"agent": "ai"}},
                ),
            )
        # The layer of vscode sets the other names in the image.
        self.assertEqual(
            set(plan.document["services"]["reserved_box"]["environment"])
            | {"NORMALBOX_VSCODE_COMMIT", "NORMALBOX_VSCODE_HARNESS_ID"},
            RESERVED_ENV_NAMES | BUILTIN_ENV_NAMES,
        )

    def draft_with_fake_feature(self, *, factory=FakeUnscopedFeature):
        registry = UnscopedFeatureRegistry(
            feature_factories=[VscodeUnscopedFeature, factory], integrations=[]
        )
        return self.draft(
            config=GuestConfig(user="dev"),
            workspace_dependency_set=select_dependency_set(registry, feature_names=registry),
            unscoped_feature_registry=registry,
        )

    def test_box_gets_the_size_of_dev_shm_of_the_flavor(self):
        ws = self.workspace(flavor=replace(VSCODE_ONLY_FLAVOR, shm_size=256 * 2**20))
        box = self.build(ws=ws).document["services"]["reserved_box"]
        self.assertEqual(box["shm_size"], 256 * 2**20)

    def test_box_gets_the_default_size_of_dev_shm_without_one_in_the_flavor(self):
        box = self.build().document["services"]["reserved_box"]
        self.assertNotIn("shm_size", box)

    def test_a_run_with_gpu_gets_the_devices_of_cdi_in_the_long_form(self):
        box = self.build(
            workspace_dependency_set=select_dependency_set(
                BUILTIN_UNSCOPED_REGISTRY,
                feature_names={"vscode", "gpu"},
                configs={"gpu": {"devices": ["nvidia.com/gpu=0:1", "nvidia.com/gpu=all"]}},
            )
        ).document["services"]["reserved_box"]
        self.assertEqual(
            box["devices"],
            [
                {
                    "source": "nvidia.com/gpu=0:1",
                    "target": "nvidia.com/gpu=0:1",
                },
                {
                    "source": "nvidia.com/gpu=all",
                    "target": "nvidia.com/gpu=all",
                },
            ],
        )

    def test_container_gets_the_contributions_of_the_recipes_of_the_features(self):
        plan = self.finish(self.draft_with_fake_feature())
        box = plan.document["services"]["reserved_box"]
        self.assertEqual(box["environment"]["FAKE_VAR"], "/workspaces/ws /home/dev")
        self.assertEqual(
            plan.document["volumes"]["normalbox-ws_feature_fake_fake"],
            {"name": "normalbox-ws_feature_fake_fake"},
        )
        self.assertIn(
            {
                "type": "volume",
                "source": "normalbox-ws_feature_fake_fake",
                "target": "/home/dev/.fake",
            },
            box["volumes"],
        )
        self.assertIn(
            {
                "type": "bind",
                "source": str(FAKE_HOST_DIRECTORY),
                "target": "/fake",
                "read_only": True,
            },
            box["volumes"],
        )
        self.assertEqual(plan.host_directories, (FAKE_HOST_DIRECTORY,))
        fake_runtime_dir = self.workspace().runtime_dir / "features" / "fake"
        self.assertEqual(
            plan.workers,
            (FakeWorker(directory=fake_runtime_dir, docker_client=TEST_DOCKER_CLIENT, warn=WARN),),
        )
        self.assertEqual(
            plan.feature_runtime_dirs, (fake_runtime_dir, fake_runtime_dir.parent / "vscode")
        )

    def test_the_warnings_of_a_recipe_reach_the_plan(self):
        warnings = self.finish(self.draft_with_fake_feature()).warnings
        self.assertIn("fake.conf is not shared", warnings)

    def test_rejects_a_recipe_that_sets_a_name_of_the_host_tools(self):
        def factory(reservation):
            return FakeUnscopedFeature(
                reservation,
                make_contribution=lambda *, spec, env_handle: ContainerContribution(
                    env={env_handle: "x"}
                ),
                env_name="NORMALBOX_WORKSPACE",
            )

        with self.assertRaisesRegex(
            CommandError, "feature fake sets names that are already set: NORMALBOX_WORKSPACE"
        ):
            self.draft_with_fake_feature(factory=factory)

    def test_rejects_a_recipe_that_sets_a_variable_without_a_handle_of_the_ledger(self):
        def factory(reservation):
            return FakeUnscopedFeature(
                reservation,
                make_contribution=lambda *, spec, env_handle: ContainerContribution(
                    env={EnvHandle(): "x"}
                ),
            )

        with self.assertRaisesRegex(
            CommandError, "feature fake sets an environment variable that it did not reserve"
        ):
            self.draft_with_fake_feature(factory=factory)

    def test_rejects_a_recipe_that_sets_a_variable_of_another_feature(self):
        def claude_handle():
            return next(
                handle
                for handle, entry in registry.env_ledger.items()
                if entry.feature_name == "claude"
            )

        def factory(reservation):
            return FakeUnscopedFeature(
                reservation,
                make_contribution=lambda *, spec, env_handle: ContainerContribution(
                    env={claude_handle(): "x"}
                ),
            )

        registry = UnscopedFeatureRegistry(
            feature_factories=[VscodeUnscopedFeature, ClaudeUnscopedFeature, factory],
            integrations=[],
        )
        with self.assertRaisesRegex(
            CommandError, "feature fake sets an environment variable that it did not reserve"
        ):
            self.draft(
                workspace_dependency_set=select_dependency_set(
                    registry, feature_names={"vscode", "fake"}
                ),
                unscoped_feature_registry=registry,
            )

    def test_shares_claude_md_of_the_config_dir_of_claude_read_only(self):
        claude_config_dir = self.base / "claude"
        (claude_config_dir / "projects" / "-workspaces-other").mkdir(parents=True)
        (claude_config_dir / "CLAUDE.md").write_text("x")
        plan = self.build(workspace_dependency_set=claude_dependency_set(claude_config_dir))
        mounts = {
            mount["target"]: mount for mount in plan.document["services"]["reserved_box"]["volumes"]
        }
        self.assertTrue(mounts["/home/vscode/.claude/CLAUDE.md"]["read_only"])

    def test_shares_no_file_of_ssh_or_git_beside_the_config_dir_of_claude(self):
        home = self.base / "home"
        (home / ".ssh").mkdir(parents=True)
        for name in ("known_hosts", "config", "id_ed25519"):
            (home / ".ssh" / name).write_text("x")
        (home / ".gitconfig").write_text("x")
        plan = self.build(workspace_dependency_set=claude_dependency_set(home / ".claude"))
        sources = [
            mount["source"] for mount in plan.document["services"]["reserved_box"]["volumes"]
        ]
        self.assertFalse(any(source.startswith(str(home / ".ssh")) for source in sources))
        self.assertNotIn(str(home / ".gitconfig"), sources)
        self.assertEqual(plan.warnings, ())

    def test_shares_only_the_projects_dir_of_the_workspace(self):
        claude_config_dir = self.base / "claude"
        plan = self.build(workspace_dependency_set=claude_dependency_set(claude_config_dir))
        mounts = {
            mount["target"]: mount for mount in plan.document["services"]["reserved_box"]["volumes"]
        }
        project_dir = mounts["/home/vscode/.claude/projects/-workspaces-ws"]
        self.assertNotIn("read_only", project_dir)
        sources = {mount["source"] for mount in mounts.values()}
        self.assertNotIn(str(claude_config_dir / "projects"), sources)
        self.assertNotIn(str(claude_config_dir), sources)
        self.assertEqual(project_dir["source"], str(claude_config_dir / "projects/-workspaces-ws"))
        self.assertEqual(plan.host_directories, (claude_config_dir / "projects/-workspaces-ws",))
        # The plan only describes the directory, and write_plan creates it.
        self.assertFalse(claude_config_dir.exists())

    def test_a_workspace_without_dind_needs_no_configuration_of_dind(self):
        draft = build_plan_draft(
            ws=self.workspace(),
            config=GuestConfig(),
            workspace_dependency_set=VSCODE_ONLY_DEPENDENCY_SET,
            app=APP,
            trust=BUILTIN_TRUST,
            docker_client=TEST_DOCKER_CLIENT,
            warn=WARN,
        )
        box = self.finish(draft).document["services"]["reserved_box"]
        self.assertNotIn("DOCKER_HOST", box["environment"])
        self.assertNotIn("/run/dind", {mount["target"] for mount in box["volumes"]})

    def test_an_error_of_a_recipe_stops_the_plan(self):
        with self.assertRaisesRegex(
            CommandError, r"^configurations\.dind must have the keys: root$"
        ):
            self.build(
                workspace_dependency_set=select_dependency_set(
                    BUILTIN_UNSCOPED_REGISTRY, feature_names={"vscode", "dind"}
                )
            )

    def test_a_run_with_dind_mounts_the_volume_of_its_dind(self):
        document = self.build(
            workspace_dependency_set=dind_dependency_set(self.base / "dockerbot")
        ).document
        box = document["services"]["reserved_box"]
        volume_name = "normalbox-ws_feature_dind_run"
        self.assertEqual(box["environment"]["DOCKER_HOST"], "unix:///run/dind/docker.sock")
        self.assertIn(
            {"type": "volume", "source": volume_name, "target": "/run/dind"}, box["volumes"]
        )
        self.assertEqual(document["volumes"][volume_name], {"name": volume_name, "external": True})

    def test_credential_proxy_relays_only_the_requested_upstreams(self):
        config = GuestConfig(
            env={"NGINX_TOKEN": WorkspaceProxyToken(), "A": "1"}, upstreams=("rxkv",)
        )
        plan = self.build(config, ws=self.workspace(upstreams=self.upstreams))
        services = plan.document["services"]
        credential_proxy = services["reserved_credential-proxy"]
        self.assertEqual(credential_proxy["networks"]["default"]["aliases"], ["rxkv"])
        self.assertEqual(
            services["reserved_box"]["depends_on"],
            ["reserved_network-holder", "reserved_credential-proxy"],
        )
        self.assertEqual(
            credential_proxy["volumes"],
            [
                {
                    "type": "bind",
                    "source": str(self.base / "run" / "normalbox" / "ws" / "proxy.conf"),
                    "target": "/etc/nginx/conf.d/default.conf",
                    "read_only": True,
                },
                {
                    "type": "bind",
                    "source": str(HOSTTOOLS_ROOT / "normalbox" / "credential_proxy" / "njs"),
                    "target": "/etc/nginx/njs",
                    "read_only": True,
                },
                {
                    "type": "bind",
                    "source": str(self.base / "rxkv-secret"),
                    "target": "/run/secrets/rxkv",
                    "read_only": True,
                },
            ],
        )
        self.assertIn("server_name rxkv;", plan.credential_proxy_config)
        self.assertNotIn("gitlab", plan.credential_proxy_config)
        env = plan.document["services"]["reserved_box"]["environment"]
        self.assertIn(f'"Bearer {env["NGINX_TOKEN"]}"', plan.credential_proxy_config)
        # The secret stays in its file, and the credential proxy reads it there.
        self.assertNotIn("rxkv-value", plan.credential_proxy_config)
        self.assertNotIn("rxkv-value", json.dumps(plan.document))

    def test_gives_a_proxy_token_of_an_upstream_only_to_that_upstream(self):
        config = GuestConfig(
            env={
                "NGINX_TOKEN": WorkspaceProxyToken(),
                "GITLAB_TOKEN": UpstreamProxyToken("gitlab"),
                "GITLAB_TOKEN_AGAIN": UpstreamProxyToken("gitlab"),
            },
            upstreams=("gitlab", "rxkv"),
        )
        plan = self.build(config, ws=self.workspace(upstreams=self.upstreams))
        env = plan.document["services"]["reserved_box"]["environment"]
        self.assertEqual(env["GITLAB_TOKEN"], env["GITLAB_TOKEN_AGAIN"])
        self.assertNotEqual(env["GITLAB_TOKEN"], env["NGINX_TOKEN"])
        text = plan.credential_proxy_config
        gitlab = text[text.index("server_name gitlab;") : text.index("server_name rxkv;")]
        rxkv = text[text.index("server_name rxkv;") :]
        self.assertIn(f'"Bearer {env["NGINX_TOKEN"]}"', gitlab)
        self.assertIn(f'"Bearer {env["GITLAB_TOKEN"]}"', gitlab)
        self.assertIn(f'"Bearer {env["NGINX_TOKEN"]}"', rxkv)
        self.assertNotIn(env["GITLAB_TOKEN"], rxkv)

    def test_an_intercepted_upstream_gets_its_host_and_the_certificates(self):
        stripe = replace(
            self.upstream("stripe-test"),
            url=UpstreamUrl.parse("https://api.stripe.com"),
            access=UpstreamAccess.INTERCEPT,
        )
        config = GuestConfig(
            env={"STRIPE_KEY": UpstreamProxyToken("stripe-test")}, upstreams=("stripe-test", "rxkv")
        )
        upstreams = {**self.upstreams, "stripe-test": stripe}
        plan = self.build(config, ws=self.workspace(upstreams=upstreams))
        services = plan.document["services"]
        credential_proxy = services["reserved_credential-proxy"]
        self.assertEqual(
            credential_proxy["networks"]["default"]["aliases"], ["rxkv", "api.stripe.com"]
        )
        run_dir = self.base / "run" / "normalbox" / "ws"
        self.assertIn(
            {
                "type": "bind",
                "source": str(run_dir / "tls"),
                "target": "/etc/nginx/tls",
                "read_only": True,
            },
            credential_proxy["volumes"],
        )
        self.assertIn(
            {
                "type": "bind",
                "source": str(run_dir / "ca.crt"),
                "target": "/run/normalbox/ca.crt",
                "read_only": True,
            },
            services["reserved_box"]["volumes"],
        )
        self.assertEqual(list(plan.intercept_tls.sites), [HostName("api.stripe.com")])
        self.assertIn("server_name api.stripe.com;", plan.credential_proxy_config)

    def test_a_run_without_intercept_has_no_certificates(self):
        plan = self.build(
            GuestConfig(upstreams=("rxkv",)), ws=self.workspace(upstreams=self.upstreams)
        )
        self.assertIsNone(plan.intercept_tls)
        self.assertNotIn(
            "/run/normalbox/ca.crt",
            [volume["target"] for volume in plan.document["services"]["reserved_box"]["volumes"]],
        )

    def test_rejects_an_upstream_that_intercepts_the_host_name_of_the_app(self):
        upstream = replace(
            self.upstream("app"),
            url=UpstreamUrl.parse("https://ws.localhost"),
            access=UpstreamAccess.INTERCEPT,
        )
        with self.assertRaisesRegex(
            CommandError,
            "^upstream app intercepts the host ws.localhost, which is the host name of the app$",
        ):
            self.build(
                GuestConfig(upstreams=("app",)), ws=self.workspace(upstreams={"app": upstream})
            )

    def test_draft_uses_no_network(self):
        with mock.patch(
            "urllib.request.urlopen", side_effect=AssertionError("the draft used the network")
        ):
            self.draft(
                config=GuestConfig(upstreams=("rxkv",)), ws=self.workspace(upstreams=self.upstreams)
            )

    def test_finish_leaves_the_draft_unchanged(self):
        draft = self.draft(
            config=GuestConfig(upstreams=("rxkv",)), ws=self.workspace(upstreams=self.upstreams)
        )
        images = ["nginx:alpine@sha256:" + digit * 64 for digit in "12"]
        plans = [
            self.finish(draft, select_nginx_image=FakeNginxImageSelection(image))
            for image in images
        ]
        for plan, image in zip(plans, images, strict=True):
            self.assertEqual(plan.document["services"]["reserved_credential-proxy"]["image"], image)

    def test_credential_proxy_uses_the_selected_image(self):
        config = GuestConfig(upstreams=("rxkv",))
        services = self.build(config, ws=self.workspace(upstreams=self.upstreams)).document[
            "services"
        ]
        self.assertEqual(
            services["reserved_credential-proxy"]["image"], "nginx:alpine@sha256:" + "d" * 64
        )

    def test_box_runs_the_command_of_the_app(self):
        box = self.build().document["services"]["reserved_box"]
        self.assertEqual(box["command"], ["/usr/local/bin/fake-app", "--fake"])

    def test_box_takes_the_commit_of_vscode_from_its_image(self):
        environment = self.build().document["services"]["reserved_box"]["environment"]
        self.assertNotIn("NORMALBOX_VSCODE_COMMIT", environment)

    def test_credential_proxy_runs_as_the_host_user(self):
        config = GuestConfig(upstreams=("rxkv",))
        credential_proxy = self.build(config, ws=self.workspace(upstreams=self.upstreams)).document[
            "services"
        ]["reserved_credential-proxy"]
        ids = f"{os.getuid()}:{os.getgid()}"
        self.assertEqual(credential_proxy["user"], ids)
        options = f"uid={os.getuid()},gid={os.getgid()},mode=0700"
        self.assertEqual(
            credential_proxy["tmpfs"], [f"/run:{options}", f"/var/cache/nginx:{options}"]
        )

    def test_credential_proxy_runs_without_privileges(self):
        config = GuestConfig(upstreams=("rxkv",))
        credential_proxy = self.build(config, ws=self.workspace(upstreams=self.upstreams)).document[
            "services"
        ]["reserved_credential-proxy"]
        self.assertEqual(credential_proxy["cap_drop"], ["ALL"])
        self.assertEqual(credential_proxy["security_opt"], ["no-new-privileges"])

    def test_rejects_an_upstream_that_is_not_granted(self):
        with self.assertRaisesRegex(CommandError, "does not grant workspace ws the upstreams"):
            self.build(GuestConfig(upstreams=("gitlab",)))

    def test_no_upstream_can_have_the_name_of_a_service(self):
        config = GuestConfig(upstreams=("rxkv",))
        services = self.build(config, ws=self.workspace(upstreams=self.upstreams)).document[
            "services"
        ]
        for name in services:
            with self.subTest(name):
                self.assertIsNone(ENTRY_NAME_RE.fullmatch(name))

    def test_no_upstream_can_have_the_host_name_of_the_app(self):
        holder = self.build().document["services"]["reserved_network-holder"]
        (app_host,) = holder["networks"]["default"]["aliases"]
        self.assertIsNone(ENTRY_NAME_RE.fullmatch(app_host))


class WritePlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        patcher = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.base / "run")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ws = Workspace(make_grant(name="ws", path=self.base))
        self.run_dir = self.base / "run" / "normalbox" / "ws"

    def plan(
        self, *, credential_proxy_config, intercept_tls=None, document=None, host_directories=()
    ):
        return ProjectPlan(
            document=document or {"name": "x"},
            seccomp_profile={"defaultAction": "SCMP_ACT_ERRNO"},
            credential_proxy_config=credential_proxy_config,
            intercept_tls=intercept_tls,
            host_directories=host_directories,
            writable_bind_sources=(),
            feature_runtime_dirs=(),
            workers=(),
            warnings=(),
        )

    def test_creates_the_host_directories(self):
        directory = self.base / "home" / "projects"
        write_plan(
            self.plan(credential_proxy_config=None, host_directories=(directory,)), ws=self.ws
        )
        self.assertTrue(directory.is_dir())

    def test_values_are_not_interpolated(self):
        document = {
            "services": {
                "reserved_box": {"environment": {"LEAK": "${GITLAB_TOKEN}", "PRICE": "5$"}}
            },
            "list": ["$A", 1],
        }
        compose_file = write_plan(
            self.plan(credential_proxy_config=None, document=document), ws=self.ws
        )
        self.assertEqual(
            json.loads(compose_file.read_text()),
            {
                "services": {
                    "reserved_box": {"environment": {"LEAK": "$${GITLAB_TOKEN}", "PRICE": "5$$"}}
                },
                "list": ["$$A", 1],
            },
        )

    def test_writes_each_file_only_for_the_owner(self):
        compose_file = write_plan(self.plan(credential_proxy_config="conf"), ws=self.ws)
        self.assertEqual(compose_file, self.run_dir / "compose.json")
        self.assertEqual(json.loads(compose_file.read_text()), {"name": "x"})
        self.assertEqual((self.run_dir / "proxy.conf").read_text(), "conf")
        self.assertEqual(
            json.loads((self.run_dir / "seccomp.json").read_text()),
            {"defaultAction": "SCMP_ACT_ERRNO"},
        )
        self.assertEqual(os.stat(self.run_dir).st_mode & 0o777, 0o700)
        for name in ("compose.json", "proxy.conf", "seccomp.json"):
            with self.subTest(name):
                self.assertEqual(os.stat(self.run_dir / name).st_mode & 0o777, 0o600)

    def test_a_run_without_credential_proxy_removes_its_old_config(self):
        write_plan(self.plan(credential_proxy_config="conf"), ws=self.ws)
        write_plan(self.plan(credential_proxy_config=None), ws=self.ws)
        self.assertFalse((self.run_dir / "proxy.conf").exists())

    def test_writes_the_certificates_and_removes_those_of_the_previous_run(self):
        def intercept_tls(host):
            return SiteCredentialSet(
                ca_certificate=f"ca of {host}",
                sites={
                    HostName(host): CertificateAndKey(certificate=f"crt {host}", key=f"key {host}")
                },
            )

        write_plan(
            self.plan(credential_proxy_config="conf", intercept_tls=intercept_tls("a.example")),
            ws=self.ws,
        )
        write_plan(
            self.plan(credential_proxy_config="conf", intercept_tls=intercept_tls("b.example")),
            ws=self.ws,
        )
        tls = self.run_dir / "tls"
        self.assertEqual((self.run_dir / "ca.crt").read_text(), "ca of b.example")
        self.assertEqual(
            sorted(path.name for path in tls.iterdir()), ["b.example.crt", "b.example.key"]
        )
        self.assertEqual((tls / "b.example.key").read_text(), "key b.example")
        self.assertEqual(os.stat(self.run_dir / "ca.crt").st_mode & 0o777, 0o644)
        self.assertEqual(os.stat(tls).st_mode & 0o777, 0o700)
        for name in ("b.example.crt", "b.example.key"):
            with self.subTest(name):
                self.assertEqual(os.stat(tls / name).st_mode & 0o777, 0o600)
        write_plan(self.plan(credential_proxy_config="conf"), ws=self.ws)
        self.assertFalse((self.run_dir / "ca.crt").exists())
        self.assertFalse(tls.exists())

    def test_remove_deletes_the_files(self):
        write_plan(
            self.plan(
                credential_proxy_config="conf",
                intercept_tls=SiteCredentialSet(
                    ca_certificate="ca",
                    sites={HostName("a.example"): CertificateAndKey(certificate="crt", key="key")},
                ),
            ),
            ws=self.ws,
        )
        remove_plan_files(self.ws)
        self.assertEqual(list(self.run_dir.iterdir()), [])
        remove_plan_files(self.ws)


if __name__ == "__main__":
    unittest.main()
