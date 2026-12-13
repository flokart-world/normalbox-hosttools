import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox.app_endpoint import AppEndpoint
from normalbox.errors import CommandError
from normalbox.guest_config import GuestConfig
from normalbox.workspace import Workspace
from tests.grant_fixtures import make_grant
from tests.yaml_fixtures import yaml_document


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / "dir-name"
        (self.root / ".normalbox").mkdir(parents=True)
        env = {
            "XDG_STATE_HOME": str(self.base / "state"),
            "XDG_RUNTIME_DIR": str(self.base / "run"),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ws = Workspace(make_grant(name="my-ws", path=self.root))

    def test_runtime_dir_falls_back_to_the_state_dir(self):
        cases = {
            "unset": {"XDG_STATE_HOME": str(self.base / "state")},
            "relative": {"XDG_STATE_HOME": str(self.base / "state"), "XDG_RUNTIME_DIR": "run"},
        }
        for label, env in cases.items():
            with self.subTest(label), mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(
                    self.ws.runtime_dir, self.base / "state" / "normalbox" / "my-ws" / "run"
                )

    def test_names_come_from_the_registration(self):
        self.assertEqual(self.ws.root, self.root)
        self.assertEqual(self.ws.container_root, "/workspaces/my-ws")
        self.assertEqual(self.ws.project, "normalbox-my-ws")
        self.assertEqual(
            self.ws.docker_volume_name("builder-state"), "normalbox-my-ws_builder-state"
        )
        self.assertEqual(
            self.ws.docker_feature_volume_name(feature_name="claude", volume_name="dotclaude"),
            "normalbox-my-ws_feature_claude_dotclaude",
        )
        self.assertEqual(self.ws.state_dir, self.base / "state" / "normalbox" / "my-ws")
        self.assertEqual(self.ws.runtime_dir, self.base / "run" / "normalbox" / "my-ws")

    def test_volumes_of_2_workspaces_have_different_names(self):
        other_ws = Workspace(make_grant(name="my-ws-vscode", path=self.root))
        self.assertNotEqual(
            self.ws.docker_volume_name("vscode-server"), other_ws.docker_volume_name("server")
        )

    def test_volumes_of_2_features_have_different_names(self):
        self.assertNotEqual(
            self.ws.docker_feature_volume_name(feature_name="claude", volume_name="cache"),
            self.ws.docker_feature_volume_name(feature_name="vscode", volume_name="cache"),
        )

    def test_loads_the_guest_config_of_the_workspace(self):
        (self.root / ".normalbox" / "config.yaml").write_bytes(
            yaml_document({"features": ["dind"]})
        )
        self.assertEqual(self.ws.load_guest_config().features, frozenset({"dind"}))

    def test_size_limit_of_the_guest_config_is_64_kib(self):
        path = self.root / ".normalbox" / "config.yaml"
        path.write_bytes(b"#" * (64 * 1024))
        self.assertEqual(self.ws.load_guest_config(), GuestConfig())
        path.write_bytes(b"#" * (64 * 1024 + 1))
        with self.assertRaisesRegex(CommandError, "larger than 65536 bytes"):
            self.ws.load_guest_config()

    def test_rejects_a_missing_guest_config(self):
        # An OSError prints its errno number and its path. The message
        # must keep only the description of the error.
        with self.assertRaisesRegex(
            CommandError, r"\.normalbox': cannot open 'config\.yaml': [^\[']+$"
        ):
            self.ws.load_guest_config()

    def test_rejects_a_guest_config_that_is_a_fifo(self):
        os.mkfifo(self.root / ".normalbox" / "config.yaml")
        with self.assertRaisesRegex(CommandError, "must be a regular file"):
            self.ws.load_guest_config()

    def test_rejects_a_guest_config_that_is_a_directory(self):
        (self.root / ".normalbox" / "config.yaml").mkdir()
        with self.assertRaisesRegex(CommandError, "must be a regular file"):
            self.ws.load_guest_config()

    def test_rejects_linked_guest_config(self):
        secret = self.base / "secret.yaml"
        secret.write_bytes(yaml_document({"env": {"A": "secret"}}))
        (self.root / ".normalbox" / "config.yaml").symlink_to(secret)
        with self.assertRaisesRegex(CommandError, "'config.yaml' must not be a symbolic link"):
            self.ws.load_guest_config()

    def link_normalbox_dir(self):
        (self.root / ".normalbox").rmdir()
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "Dockerfile").write_text("FROM scratch\n")
        (outside / "config.yaml").write_bytes(yaml_document({"env": {"A": "secret"}}))
        (self.root / ".normalbox").symlink_to(outside)

    def test_guest_config_in_a_linked_normalbox_dir_is_not_read(self):
        self.link_normalbox_dir()
        with self.assertRaisesRegex(
            CommandError, r"\.normalbox' must be a directory and not a symbolic link"
        ):
            self.ws.load_guest_config()

    def test_linked_normalbox_dir_is_not_copied(self):
        self.link_normalbox_dir()
        target = self.base / "copy"
        target.mkdir()
        with self.assertRaisesRegex(
            CommandError, r"\.normalbox' must be a directory and not a symbolic link"
        ):
            self.ws.copy_normalbox_dir(target)
        self.assertEqual(list(target.iterdir()), [])

    def test_copies_the_normalbox_dir(self):
        (self.root / ".normalbox" / "Dockerfile").write_text("FROM scratch\n")
        target = self.base / "copy"
        target.mkdir()
        self.ws.copy_normalbox_dir(target)
        self.assertEqual((target / "Dockerfile").read_text(), "FROM scratch\n")

    def test_rejects_a_workspace_without_normalbox_dir(self):
        (self.root / ".normalbox").rmdir()
        with self.assertRaisesRegex(CommandError, r"cannot open .*\.normalbox"):
            self.ws.load_guest_config()

    def test_requires_a_real_root(self):
        (self.base / "link").symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "is not a real path"):
            Workspace(make_grant(name="my-ws", path=self.base / "link"))

    def test_token_is_kept_in_the_runtime_dir(self):
        token = self.ws.issue_token()
        self.assertEqual((self.base / "run" / "normalbox" / "my-ws" / "token").read_text(), token)
        self.ws.remove_token()
        self.assertFalse(self.ws.token_path.exists())

    def test_the_endpoint_of_the_app_has_a_host_name_under_localhost(self):
        self.assertEqual(
            self.ws.app_endpoint(gateway_port=47100),
            AppEndpoint(app_host="my-ws.localhost", gateway_port=47100),
        )

    def test_port_of_the_gateway_is_kept_in_the_state_dir(self):
        port = self.ws.reserve_gateway_port()
        self.assertEqual(
            (self.base / "state" / "normalbox" / "my-ws" / "port").read_text(), f"{port}\n"
        )
        self.assertEqual(self.ws.reserve_gateway_port(), port)


if __name__ == "__main__":
    unittest.main()
