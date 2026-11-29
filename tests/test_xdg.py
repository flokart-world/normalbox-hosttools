import os
import unittest
from pathlib import Path
from unittest import mock

from normalbox.xdg import config_home, data_home, runtime_home, state_home


class XdgTest(unittest.TestCase):
    def test_uses_absolute_values(self):
        env = {
            "HOME": "/home/person",
            "XDG_CONFIG_HOME": "/config",
            "XDG_DATA_HOME": "/data",
            "XDG_STATE_HOME": "/state",
            "XDG_RUNTIME_DIR": "/run/user/1000",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(config_home(), Path("/config"))
            self.assertEqual(data_home(), Path("/data"))
            self.assertEqual(state_home(), Path("/state"))
            self.assertEqual(runtime_home(), Path("/run/user/1000"))

    def test_ignores_invalid_values(self):
        cases = {
            "unset": {"HOME": "/home/person"},
            "empty": {
                "HOME": "/home/person",
                "XDG_CONFIG_HOME": "",
                "XDG_DATA_HOME": "",
                "XDG_STATE_HOME": "",
                "XDG_RUNTIME_DIR": "",
            },
            "relative": {
                "HOME": "/home/person",
                "XDG_CONFIG_HOME": "config",
                "XDG_DATA_HOME": "data",
                "XDG_STATE_HOME": "state",
                "XDG_RUNTIME_DIR": "run",
            },
        }
        for label, env in cases.items():
            with self.subTest(label), mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(config_home(), Path("/home/person/.config"))
                self.assertEqual(data_home(), Path("/home/person/.local/share"))
                self.assertEqual(state_home(), Path("/home/person/.local/state"))
                self.assertIsNone(runtime_home())


if __name__ == "__main__":
    unittest.main()
