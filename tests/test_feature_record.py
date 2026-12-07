import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox.errors import CommandError
from normalbox.feature_record import (
    feature_record_path,
    read_feature_record,
    remove_feature_record,
    write_feature_record,
)
from normalbox.workspace import Workspace
from tests.grant_fixtures import make_grant


class FeatureRecordTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        root = base / "ws"
        root.mkdir()
        patcher = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(base / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ws = Workspace(make_grant(name="ws", path=root))

    def test_reads_the_names_that_were_written(self):
        write_feature_record(ws=self.ws, names=["vscode", "dind"])
        self.assertEqual(read_feature_record(self.ws), frozenset({"vscode", "dind"}))
        self.assertEqual(feature_record_path(self.ws).read_text(), '["dind", "vscode"]\n')

    def test_only_the_owner_can_read_the_record(self):
        write_feature_record(ws=self.ws, names=["vscode"])
        mode = stat.S_IMODE(feature_record_path(self.ws).stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_no_record_gives_no_name(self):
        self.assertEqual(read_feature_record(self.ws), frozenset())

    def test_rejects_an_invalid_record(self):
        cases = {
            "not json": (b"[", "is not valid JSON"),
            "not a list": (b'{"dind": true}', "must be a list of the names of features"),
            "not a string": (b"[1]", "must be a list of the names of features"),
            "not UTF-8": (b"\xff", "cannot read"),
        }
        write_feature_record(ws=self.ws, names=[])
        for label, (data, message) in cases.items():
            feature_record_path(self.ws).write_bytes(data)
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                read_feature_record(self.ws)

    def test_rejects_a_record_that_is_a_directory(self):
        feature_record_path(self.ws).mkdir(parents=True)
        with self.assertRaisesRegex(CommandError, "cannot read"):
            read_feature_record(self.ws)

    def test_remove_ignores_a_missing_record(self):
        write_feature_record(ws=self.ws, names=["vscode"])
        remove_feature_record(self.ws)
        remove_feature_record(self.ws)
        self.assertFalse(feature_record_path(self.ws).exists())


if __name__ == "__main__":
    unittest.main()
