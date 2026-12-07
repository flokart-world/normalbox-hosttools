import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox.hosttools_dirs import (
    hosttools_config_dir,
    hosttools_data_dir,
    hosttools_runtime_dir,
    hosttools_state_dir,
    make_hosttools_state_dir,
)


class HosttoolsDirectoryTest(unittest.TestCase):
    def test_puts_the_directories_under_the_base_directories(self):
        env = {
            "XDG_CONFIG_HOME": "/config",
            "XDG_DATA_HOME": "/data",
            "XDG_STATE_HOME": "/state",
            "XDG_RUNTIME_DIR": "/run/user/1000",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(hosttools_config_dir(), Path("/config/normalbox"))
            self.assertEqual(hosttools_data_dir(), Path("/data/normalbox"))
            self.assertEqual(hosttools_state_dir(), Path("/state/normalbox"))
            self.assertEqual(hosttools_runtime_dir(), Path("/run/user/1000/normalbox"))

    def test_has_no_runtime_directory_without_a_runtime_home(self):
        with mock.patch.dict(os.environ, {"HOME": "/home/person"}, clear=True):
            self.assertIsNone(hosttools_runtime_dir())

    def test_make_creates_the_state_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_STATE_HOME": f"{tmp}/state"}
            with mock.patch.dict(os.environ, env, clear=True):
                directory = make_hosttools_state_dir()
                self.assertTrue(directory.is_dir())
                self.assertEqual(make_hosttools_state_dir(), directory)


if __name__ == "__main__":
    unittest.main()
