import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox.paths import app_state_home, make_app_state_home


class PathsTest(unittest.TestCase):
    def test_state_is_kept_under_the_xdg_state_home(self):
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "/state"}, clear=True):
            self.assertEqual(app_state_home(), Path("/state/normalbox"))

    def test_make_creates_the_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_STATE_HOME": f"{tmp}/state"}
            with mock.patch.dict(os.environ, env, clear=True):
                directory = make_app_state_home()
                self.assertTrue(directory.is_dir())
                self.assertEqual(make_app_state_home(), directory)


if __name__ == "__main__":
    unittest.main()
