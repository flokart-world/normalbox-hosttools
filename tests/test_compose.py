import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox import HOSTTOOLS_ROOT
from normalbox.compose import (
    RESERVED_ENV_NAMES,
    ProjectPlan,
    build_plan_draft,
    remove_plan_files,
    write_plan,
)
from normalbox.config import Config, GeneratedSource
from normalbox.errors import CommandError
from normalbox.features.base import DependencySet
from normalbox.features.vscode import VscodeConfiguration
from normalbox.flavors import Flavor
from normalbox.integrations.claude_vscode import ClaudeVscodeIntegration
from normalbox.seccomp import build_profile
from normalbox.trust import Trust, Upstream, UpstreamType
from normalbox.workspace import Workspace
from tests.grant_fixtures import make_grant
from tests.workspace_dependencies_fixtures import DIND_DEPENDENCIES, VSCODE_ONLY_DEPENDENCIES


class FakeNginxImageSource:
    def __init__(self, image):
        self.image = image
        self.call_count = 0

    def record_and_select(self):
        self.call_count += 1
        return self.image


class BuildPlanTest(unittest.TestCase):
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
        self.nginx_image_source = FakeNginxImageSource("nginx:alpine@sha256:" + "d" * 64)

    def upstream(self, name):
        path = self.base / f"{name}-secret"
        path.write_text(f"{name}-value\n")
        os.chmod(path, 0o600)
        return Upstream(
            name=name, type=UpstreamType.BEARER, url=f"https://{name}.example.com", secret_path=path
        )

    def workspace(self, **grant):
        return Workspace(make_grant(name="ws", path=self.root, **grant))

    def draft(
        self,
        config=None,
        *,
        workspace_dependencies=VSCODE_ONLY_DEPENDENCIES,
        ws=None,
        host_home=None,
    ):
        return build_plan_draft(
            ws or self.workspace(),
            config or Config(),
            workspace_dependencies=workspace_dependencies,
            trust=Trust(home=host_home, dind_root=self.base / "dockerbot"),
            port=47100,
        )

    def build(
        self,
        config=None,
        *,
        workspace_dependencies=VSCODE_ONLY_DEPENDENCIES,
        ws=None,
        host_home=None,
    ):
        return self.finish(
            self.draft(
                config, workspace_dependencies=workspace_dependencies, ws=ws, host_home=host_home
            )
        )

    def finish(self, draft, nginx_image_source=None):
        return draft.finish(nginx_image_source=nginx_image_source or self.nginx_image_source)

    def test_box_runs_the_image_of_the_workspace_as_the_user(self):
        box = self.build(Config(user="dev")).document["services"]["box"]
        self.assertEqual(box["image"], "normalbox-ws")
        self.assertEqual(box["user"], "dev")
        self.assertEqual(box["working_dir"], "/workspaces/ws")
        self.assertIs(box["init"], True)

    def test_timezone_of_the_host_is_shared_when_it_exists(self):
        timezone = self.base / "timezone"
        mount = {
            "type": "bind",
            "source": str(timezone),
            "target": str(timezone),
            "read_only": True,
        }
        with mock.patch("normalbox.compose._TIMEZONE_FILE", str(timezone)):
            self.assertNotIn(mount, self.build().document["services"]["box"]["volumes"])
            timezone.write_text("Asia/Tokyo\n")
            self.assertIn(mount, self.build().document["services"]["box"]["volumes"])

    def test_editor_is_published_only_on_loopback(self):
        box = self.build().document["services"]["box"]
        self.assertEqual(box["ports"], ["127.0.0.1:47100:8000"])

    def test_box_has_a_new_tmp_at_each_start(self):
        box = self.build().document["services"]["box"]
        self.assertEqual(box["tmpfs"], ["/tmp:size=2g,mode=1777,exec"])

    def test_box_takes_its_ports_from_the_callback_ports(self):
        box = self.build().document["services"]["box"]
        self.assertEqual(box["sysctls"], {"net.ipv4.ip_local_port_range": "20000 29999"})

    def test_box_has_no_extra_privileges(self):
        box = self.build().document["services"]["box"]
        for key in ("privileged", "cap_add", "devices", "network_mode", "pid", "ipc"):
            with self.subTest(key):
                self.assertNotIn(key, box)

    def test_box_runs_with_the_seccomp_profile(self):
        plan = self.build()
        box = plan.document["services"]["box"]
        profile_path = self.base / "run" / "normalbox" / "ws" / "seccomp.json"
        self.assertEqual(box["security_opt"], [f"seccomp={profile_path}"])
        self.assertEqual(plan.seccomp_profile, build_profile())

    def test_box_mounts_the_token_read_only(self):
        box = self.build().document["services"]["box"]
        self.assertIn(
            {
                "type": "bind",
                "source": str(self.base / "run" / "normalbox" / "ws" / "token"),
                "target": "/run/normalbox/token",
                "read_only": True,
            },
            box["volumes"],
        )

    def test_state_of_the_editor_is_kept_in_named_volumes(self):
        document = self.build().document
        names = ["normalbox-ws-claude", "normalbox-ws-vscode-cli", "normalbox-ws-vscode-server"]
        self.assertEqual(document["volumes"], {name: {"name": name} for name in names})
        volumes = document["services"]["box"]["volumes"]
        targets = {
            mount["source"]: mount["target"] for mount in volumes if mount["type"] == "volume"
        }
        self.assertEqual(
            targets,
            {
                "normalbox-ws-claude": "/home/vscode/.claude",
                "normalbox-ws-vscode-cli": "/home/vscode/.vscode/cli",
                "normalbox-ws-vscode-server": "/home/vscode/.vscode-server",
            },
        )

    def test_box_mounts_the_workspace(self):
        box = self.build().document["services"]["box"]
        self.assertIn(
            {"type": "bind", "source": str(self.root), "target": "/workspaces/ws"}, box["volumes"]
        )

    def test_no_proxy_runs_without_upstreams(self):
        plan = self.build()
        self.assertNotIn("proxy", plan.document["services"])
        self.assertIsNone(plan.proxy_config)
        self.assertEqual(self.nginx_image_source.call_count, 0)

    def test_callback_sites_select_no_image_of_nginx(self):
        self.build(ws=self.workspace(callback_origins=frozenset({"https://a.example"})))
        self.assertEqual(self.nginx_image_source.call_count, 0)

    def test_missing_home_and_ssh_agent_each_warn(self):
        warnings = self.build().warnings
        self.assertEqual(len(warnings), 2)
        self.assertIn("has no home", warnings[0])
        self.assertIn("no ssh_agent", warnings[1])

    def test_config_env_reaches_the_box(self):
        plan = self.build(Config(env={"A": "1"}))
        env = plan.document["services"]["box"]["environment"]
        self.assertEqual(env["A"], "1")
        self.assertEqual(env["NORMALBOX_WORKSPACE"], "/workspaces/ws")

    def test_box_installs_the_extensions_of_the_integrations_and_of_the_flavor(self):
        flavor = Flavor(
            app="vscode",
            configurations={
                "vscode": VscodeConfiguration(
                    features=frozenset({"claude"}), extensions=("rust-lang.rust-analyzer",)
                )
            },
        )
        workspace_dependencies = DependencySet(
            feature_names=frozenset({"vscode", "claude"}), integrations=(ClaudeVscodeIntegration(),)
        )
        box = self.build(
            workspace_dependencies=workspace_dependencies, ws=self.workspace(flavor=flavor)
        ).document["services"]["box"]
        self.assertEqual(
            box["environment"]["NORMALBOX_EXTENSIONS"],
            "Anthropic.claude-code rust-lang.rust-analyzer",
        )

    def test_box_installs_no_extension_without_one_in_the_features_or_the_flavor(self):
        box = self.build().document["services"]["box"]
        self.assertEqual(box["environment"]["NORMALBOX_EXTENSIONS"], "")

    def test_box_listens_on_the_port_that_is_published(self):
        box = self.build().document["services"]["box"]
        self.assertEqual(box["environment"]["NORMALBOX_EDITOR_PORT"], "8000")
        self.assertEqual(box["ports"], ["127.0.0.1:47100:8000"])

    def test_rejects_env_that_sets_a_name_of_the_host_tools(self):
        for name in sorted(RESERVED_ENV_NAMES):
            with (
                self.subTest(name),
                self.assertRaisesRegex(CommandError, f"must not set .*: {name}"),
            ):
                self.build(Config(env={name: "x"}))

    def test_reserved_names_cover_every_name_that_the_compose_file_sets(self):
        agent = self.base / "agent.sock"
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(os.fspath(agent))
            (self.base / "dockerbot" / "ws").mkdir(parents=True)
            plan = self.build(
                workspace_dependencies=DIND_DEPENDENCIES, ws=self.workspace(ssh_agent=agent)
            )
        self.assertEqual(
            set(plan.document["services"]["box"]["environment"])
            | {"NORMALBOX_COMMIT", "NORMALBOX_HARNESS_ID"},
            RESERVED_ENV_NAMES,
        )

    def test_shares_the_files_of_the_host_home_read_only(self):
        home = self.base / "home"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / "CLAUDE.md").write_text("x")
        (home / ".claude" / "projects" / "-workspaces-other").mkdir(parents=True)
        (home / ".gitconfig").write_text("x")
        (home / ".ssh").mkdir()
        for name in ("known_hosts", "config", "id_ed25519"):
            (home / ".ssh" / name).write_text("x")
        plan = self.build(host_home=home)
        mounts = {mount["target"]: mount for mount in plan.document["services"]["box"]["volumes"]}
        for target in (
            "/home/vscode/.claude/CLAUDE.md",
            "/home/vscode/.gitconfig",
            "/home/vscode/.ssh/known_hosts",
            "/home/vscode/.ssh/config",
        ):
            with self.subTest(target):
                self.assertTrue(mounts[target]["read_only"])
        self.assertNotIn("/home/vscode/.ssh/id_ed25519", mounts)

    def test_shares_only_the_projects_dir_of_the_workspace(self):
        home = self.base / "home"
        plan = self.build(host_home=home)
        mounts = {mount["target"]: mount for mount in plan.document["services"]["box"]["volumes"]}
        project_dir = mounts["/home/vscode/.claude/projects/-workspaces-ws"]
        self.assertNotIn("read_only", project_dir)
        sources = {mount["source"] for mount in mounts.values()}
        self.assertNotIn(str(home / ".claude" / "projects"), sources)
        self.assertNotIn(str(home / ".claude"), sources)
        self.assertEqual(project_dir["source"], str(home / ".claude/projects/-workspaces-ws"))
        self.assertEqual(plan.host_directories, (home / ".claude/projects/-workspaces-ws",))
        # The plan only describes the directory, and write_plan creates it.
        self.assertFalse(home.exists())

    def test_ssh_agent_of_the_grant_is_mounted(self):
        agent = self.base / "agent.sock"
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(os.fspath(agent))
            plan = self.build(ws=self.workspace(ssh_agent=agent))
        box = plan.document["services"]["box"]
        self.assertIn(str(agent), {mount["source"] for mount in box["volumes"]})
        self.assertEqual(box["environment"]["SSH_AUTH_SOCK"], "/run/normalbox/ssh-agent.sock")

    def test_ssh_agent_must_be_a_socket(self):
        not_socket = self.base / "agent.sock"
        not_socket.write_text("")
        with self.assertRaisesRegex(CommandError, "is not a socket"):
            self.build(ws=self.workspace(ssh_agent=not_socket))

    def test_a_workspace_without_dind_needs_no_dind_root(self):
        draft = build_plan_draft(
            self.workspace(),
            Config(),
            workspace_dependencies=VSCODE_ONLY_DEPENDENCIES,
            trust=Trust(),
            port=47100,
        )
        box = self.finish(draft).document["services"]["box"]
        self.assertNotIn("DOCKER_HOST", box["environment"])
        self.assertNotIn("/run/dind", {mount["target"] for mount in box["volumes"]})

    def test_dind_requires_the_dind_root(self):
        with self.assertRaisesRegex(
            CommandError, "workspace ws has the feature dind, but trust.yaml has no dind_root"
        ):
            build_plan_draft(
                self.workspace(),
                Config(),
                workspace_dependencies=DIND_DEPENDENCIES,
                trust=Trust(),
                port=47100,
            )

    def test_dind_requires_directory(self):
        with self.assertRaisesRegex(
            CommandError, "Start the dind of workspace ws on the host first"
        ):
            self.build(workspace_dependencies=DIND_DEPENDENCIES)
        (self.base / "dockerbot" / "ws").mkdir(parents=True)
        box = self.build(workspace_dependencies=DIND_DEPENDENCIES).document["services"]["box"]
        self.assertEqual(box["environment"]["DOCKER_HOST"], "unix:///run/dind/docker.sock")
        self.assertIn(
            str(self.base / "dockerbot" / "ws"), {mount["source"] for mount in box["volumes"]}
        )

    def test_proxy_relays_only_the_requested_upstreams(self):
        config = Config(
            env={"NGINX_TOKEN": GeneratedSource.PROXY_TOKEN, "A": "1"}, upstreams=("rxkv",)
        )
        plan = self.build(config, ws=self.workspace(upstreams=self.upstreams))
        services = plan.document["services"]
        proxy = services["proxy"]
        self.assertEqual(proxy["networks"]["default"]["aliases"], ["rxkv"])
        self.assertEqual(services["box"]["depends_on"], ["proxy"])
        self.assertEqual(
            proxy["volumes"],
            [
                {
                    "type": "bind",
                    "source": str(self.base / "run" / "normalbox" / "ws" / "proxy.conf"),
                    "target": "/etc/nginx/conf.d/default.conf",
                    "read_only": True,
                },
                {
                    "type": "bind",
                    "source": str(HOSTTOOLS_ROOT / "proxy" / "bearer.js"),
                    "target": "/etc/nginx/njs/bearer.js",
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
        self.assertIn("server_name rxkv;", plan.proxy_config)
        self.assertNotIn("gitlab", plan.proxy_config)
        env = plan.document["services"]["box"]["environment"]
        self.assertIn(f'"Bearer {env["NGINX_TOKEN"]}"', plan.proxy_config)
        # The secret stays in its file, and the proxy reads it there.
        self.assertNotIn("rxkv-value", plan.proxy_config)
        self.assertNotIn("rxkv-value", json.dumps(plan.document))

    def test_draft_uses_no_network(self):
        with mock.patch(
            "urllib.request.urlopen", side_effect=AssertionError("the draft used the network")
        ):
            self.draft(Config(upstreams=("rxkv",)), ws=self.workspace(upstreams=self.upstreams))

    def test_finish_leaves_the_draft_unchanged(self):
        draft = self.draft(Config(upstreams=("rxkv",)), ws=self.workspace(upstreams=self.upstreams))
        images = ["nginx:alpine@sha256:" + digit * 64 for digit in "12"]
        plans = [self.finish(draft, FakeNginxImageSource(image)) for image in images]
        for plan, image in zip(plans, images, strict=True):
            self.assertEqual(plan.document["services"]["proxy"]["image"], image)

    def test_proxy_uses_the_selected_image(self):
        config = Config(upstreams=("rxkv",))
        services = self.build(config, ws=self.workspace(upstreams=self.upstreams)).document[
            "services"
        ]
        self.assertEqual(services["proxy"]["image"], "nginx:alpine@sha256:" + "d" * 64)

    def test_box_takes_the_commit_of_the_editor_from_its_image(self):
        environment = self.build().document["services"]["box"]["environment"]
        self.assertNotIn("NORMALBOX_COMMIT", environment)

    def test_proxy_runs_as_the_host_user(self):
        config = Config(upstreams=("rxkv",))
        proxy = self.build(config, ws=self.workspace(upstreams=self.upstreams)).document[
            "services"
        ]["proxy"]
        ids = f"{os.getuid()}:{os.getgid()}"
        self.assertEqual(proxy["user"], ids)
        options = f"uid={os.getuid()},gid={os.getgid()},mode=0700"
        self.assertEqual(proxy["tmpfs"], [f"/run:{options}", f"/var/cache/nginx:{options}"])

    def test_rejects_an_upstream_that_is_not_granted(self):
        with self.assertRaisesRegex(CommandError, "does not grant workspace ws the upstreams"):
            self.build(Config(upstreams=("gitlab",)))

    def test_rejects_an_upstream_with_the_name_of_a_service(self):
        ws = self.workspace(upstreams={"box": self.upstream("box")})
        with self.assertRaisesRegex(
            CommandError, "must not have the name of a service of normalbox: box"
        ):
            self.build(Config(upstreams=("box",)), ws=ws)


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

    def plan(self, proxy_config, *, document=None, host_directories=()):
        return ProjectPlan(
            document=document or {"name": "x"},
            seccomp_profile={"defaultAction": "SCMP_ACT_ERRNO"},
            proxy_config=proxy_config,
            host_directories=host_directories,
            warnings=(),
        )

    def test_creates_the_host_directories(self):
        directory = self.base / "home" / "projects"
        write_plan(self.ws, self.plan(None, host_directories=(directory,)))
        self.assertTrue(directory.is_dir())

    def test_values_are_not_interpolated(self):
        document = {
            "services": {"box": {"environment": {"LEAK": "${GITLAB_TOKEN}", "PRICE": "5$"}}},
            "list": ["$A", 1],
        }
        compose_file = write_plan(self.ws, self.plan(None, document=document))
        self.assertEqual(
            json.loads(compose_file.read_text()),
            {
                "services": {"box": {"environment": {"LEAK": "$${GITLAB_TOKEN}", "PRICE": "5$$"}}},
                "list": ["$$A", 1],
            },
        )

    def test_writes_each_file_only_for_the_owner(self):
        compose_file = write_plan(self.ws, self.plan("conf"))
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

    def test_a_run_without_proxy_removes_the_old_proxy_config(self):
        write_plan(self.ws, self.plan("conf"))
        write_plan(self.ws, self.plan(None))
        self.assertFalse((self.run_dir / "proxy.conf").exists())

    def test_remove_deletes_the_files(self):
        write_plan(self.ws, self.plan("conf"))
        remove_plan_files(self.ws)
        self.assertEqual(list(self.run_dir.iterdir()), [])
        remove_plan_files(self.ws)


if __name__ == "__main__":
    unittest.main()
