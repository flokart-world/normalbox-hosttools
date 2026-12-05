import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox.builtin_registry import BUILTIN_REGISTRY
from normalbox.config import Config
from normalbox.errors import CommandError
from normalbox.trust import WorkspaceGrant
from normalbox.workspace import Workspace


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
        self.ws = Workspace(WorkspaceGrant(name="my-ws", path=self.root))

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
        self.assertEqual(self.ws.state_dir, self.base / "state" / "normalbox" / "my-ws")
        self.assertEqual(self.ws.runtime_dir, self.base / "run" / "normalbox" / "my-ws")

    def test_loads_the_config_of_the_workspace(self):
        (self.root / ".normalbox" / "config.yaml").write_text("features: [dind]\n")
        self.assertEqual(self.ws.load_config(BUILTIN_REGISTRY).features, frozenset({"dind"}))

    def test_rejects_a_feature_that_is_not_in_the_registry(self):
        cases = {
            "unknown feature": ("features: [gpu]\n", "feature 'gpu' in features must be one of"),
            "feature in capitals": ("features: [DIND]\n", "feature 'DIND' in features"),
        }
        for label, (text, message) in cases.items():
            (self.root / ".normalbox" / "config.yaml").write_text(text)
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                self.ws.load_config(BUILTIN_REGISTRY)

    def test_size_limit_of_the_config_is_64_kib(self):
        path = self.root / ".normalbox" / "config.yaml"
        path.write_bytes(b"#" * (64 * 1024))
        self.assertEqual(self.ws.load_config(BUILTIN_REGISTRY), Config())
        path.write_bytes(b"#" * (64 * 1024 + 1))
        with self.assertRaisesRegex(CommandError, "larger than 65536 bytes"):
            self.ws.load_config(BUILTIN_REGISTRY)

    def test_rejects_a_missing_config(self):
        with self.assertRaisesRegex(CommandError, r"\.normalbox: cannot open config\.yaml"):
            self.ws.load_config(BUILTIN_REGISTRY)

    def test_rejects_a_config_that_is_a_fifo(self):
        os.mkfifo(self.root / ".normalbox" / "config.yaml")
        with self.assertRaisesRegex(CommandError, "must be a regular file"):
            self.ws.load_config(BUILTIN_REGISTRY)

    def test_rejects_a_config_that_is_a_directory(self):
        (self.root / ".normalbox" / "config.yaml").mkdir()
        with self.assertRaisesRegex(CommandError, "must be a regular file"):
            self.ws.load_config(BUILTIN_REGISTRY)

    def test_rejects_linked_config(self):
        secret = self.base / "secret.yaml"
        secret.write_text("env:\n  A: 'secret'\n")
        (self.root / ".normalbox" / "config.yaml").symlink_to(secret)
        with self.assertRaisesRegex(CommandError, "config.yaml must not be a symbolic link"):
            self.ws.load_config(BUILTIN_REGISTRY)

    def link_normalbox_dir(self):
        (self.root / ".normalbox").rmdir()
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "Dockerfile").write_text("FROM scratch\n")
        (outside / "config.yaml").write_text("env:\n  A: 'secret'\n")
        (self.root / ".normalbox").symlink_to(outside)

    def test_config_in_a_linked_normalbox_dir_is_not_read(self):
        self.link_normalbox_dir()
        with self.assertRaisesRegex(
            CommandError, r"\.normalbox must be a directory and not a symbolic link"
        ):
            self.ws.load_config(BUILTIN_REGISTRY)

    def test_linked_normalbox_dir_is_not_copied(self):
        self.link_normalbox_dir()
        target = self.base / "copy"
        target.mkdir()
        with self.assertRaisesRegex(
            CommandError, r"\.normalbox must be a directory and not a symbolic link"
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
            self.ws.load_config(BUILTIN_REGISTRY)

    def test_requires_a_real_root(self):
        (self.base / "link").symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "is not a real path"):
            Workspace(WorkspaceGrant(name="my-ws", path=self.base / "link"))

    def test_token_is_kept_in_the_runtime_dir(self):
        token = self.ws.issue_token()
        self.assertEqual((self.base / "run" / "normalbox" / "my-ws" / "token").read_text(), token)
        self.ws.remove_token()
        self.assertFalse(self.ws.token_path.exists())

    def test_port_is_kept_in_the_state_dir(self):
        port = self.ws.reserve_port()
        self.assertEqual(
            (self.base / "state" / "normalbox" / "my-ws" / "port").read_text(), f"{port}\n"
        )
        self.assertEqual(self.ws.reserve_port(), port)


if __name__ == "__main__":
    unittest.main()
