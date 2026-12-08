import base64
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from normalbox.features.vscode import harness
from tests import TESTS_ROOT

_RUNNER_DIR = TESTS_ROOT / "features" / "vscode" / "harness"

_RUNNER = _RUNNER_DIR / "runner.js"


class HarnessScriptTest(unittest.TestCase):
    def setUp(self):
        # The tests fail without node, because the extension shows the
        # problems of the start and nothing else checks it.
        if shutil.which("node") is None:
            self.fail("node is required to test the harness")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.status_dir = Path(self.tmp.name)

    def run_extension(self, *, sets_status_dir=True, **overrides):
        process_env = {
            **os.environ,
            "SCRIPT": str(harness.SOURCE_DIR / "extension.js"),
            **overrides,
        }
        if sets_status_dir:
            process_env["NORMALBOX_STATUS_DIR"] = str(self.status_dir)
        else:
            process_env.pop("NORMALBOX_STATUS_DIR", None)
        output = subprocess.run(
            ["node", _RUNNER], env=process_env, capture_output=True, text=True, check=True
        ).stdout
        return json.loads(output)

    def test_shows_each_problem_once_including_later_ones(self):
        (self.status_dir / "problems").write_text("first problem\nsecond problem\n")
        result = self.run_extension(LATE_PROBLEM="late problem\n", POLLS="2")
        self.assertEqual(
            result["shown"],
            [
                [f"normalbox: {problem}", "Show log"]
                for problem in ("first problem", "second problem", "late problem")
            ],
        )

    def test_polls_the_problems_file(self):
        (self.status_dir / "problems").write_text("")
        result = self.run_extension()
        self.assertEqual(result["watched"], [[str(self.status_dir / "problems"), 2000]])

    def test_opens_the_log_when_the_person_asks(self):
        (self.status_dir / "problems").write_text("a problem\n")
        result = self.run_extension(CHOICE="Show log")
        self.assertEqual(result["opened"], [str(self.status_dir / "start.log")])

    def test_shows_a_log_that_cannot_be_opened(self):
        (self.status_dir / "problems").write_text("a problem\n")
        result = self.run_extension(CHOICE="Show log", OPEN_FAILS="1")
        self.assertEqual(result["shown"][1], ["normalbox: cannot open the log: no document"])

    def test_shows_a_problems_file_that_cannot_be_read_once(self):
        # The file does not exist.
        result = self.run_extension(POLLS="2")
        self.assertEqual(len(result["shown"]), 1)
        self.assertIn("cannot read", result["shown"][0][0])

    def test_shows_a_missing_status_dir(self):
        result = self.run_extension(sets_status_dir=False)
        self.assertEqual(result["shown"], [["normalbox: NORMALBOX_STATUS_DIR is not set"]])


_OSC52_RUNNER = _RUNNER_DIR / "osc52-runner.js"


_BEL = "\x07"
_ST = "\x1b\\"


def _osc52(*, text, terminator=_BEL, selection="c"):
    return f"\x1b]52;{selection};{base64.b64encode(text.encode()).decode()}{terminator}"


class HarnessOsc52Test(unittest.TestCase):
    def setUp(self):
        if shutil.which("node") is None:
            self.fail("node is required to test the harness")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # The problems of the start are empty, so the messages are only
        # those of the copy.
        self.status_dir = Path(self.tmp.name)
        (self.status_dir / "problems").write_text("")

    def run_executions(self, executions, **overrides):
        executions_file = self.status_dir / "executions.json"
        executions_file.write_text(json.dumps(executions))
        process_env = {
            **os.environ,
            "SCRIPT": str(harness.SOURCE_DIR / "extension.js"),
            "EXECUTIONS_FILE": str(executions_file),
            "NORMALBOX_STATUS_DIR": str(self.status_dir),
            **overrides,
        }
        output = subprocess.run(
            ["node", _OSC52_RUNNER],
            env=process_env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return json.loads(output)

    def test_writes_the_text_of_each_sequence(self):
        result = self.run_executions(
            [[f"a{_osc52(text='first')}b{_osc52(text='second', terminator=_ST)}c"]]
        )
        self.assertEqual(result["written"], ["first", "second"])

    def test_writes_for_any_selection(self):
        executions = [[_osc52(text="text", selection=selection)] for selection in ("p", "s", "")]
        result = self.run_executions(executions)
        self.assertEqual(result["written"], ["text"] * 3)

    def test_decodes_utf_8(self):
        result = self.run_executions([[_osc52(text="日本語 ✓")]])
        self.assertEqual(result["written"], ["日本語 ✓"])

    def test_finds_a_sequence_split_at_any_position(self):
        for terminator in (_BEL, _ST):
            output = f"x{_osc52(text='text', terminator=terminator)}y"
            executions = [
                [output[:split_position], output[split_position:]]
                for split_position in range(len(output) + 1)
            ]
            with self.subTest(terminator=terminator):
                result = self.run_executions(executions)
                self.assertEqual(result["written"], ["text"] * len(executions))

    def test_keeps_the_output_of_each_execution_apart(self):
        sequence = _osc52(text="text")
        result = self.run_executions([[sequence[:4]], [sequence[4:]]])
        self.assertEqual(result["written"], [])

    def test_ignores_a_query_and_a_sequence_without_a_selection(self):
        result = self.run_executions([["\x1b]52;c;?\x07", "\x1b]52;dGV4dA==\x07"]])
        self.assertEqual(result["written"], [])

    def test_ignores_other_sequences(self):
        result = self.run_executions([["\x1b]0;title\x07\x1b]520;c;dGV4dA==\x07"]])
        self.assertEqual(result["written"], [])

    def test_shows_a_failed_write(self):
        result = self.run_executions([[_osc52(text="text")]], WRITE_FAILS="1")
        self.assertIn("normalbox: cannot write the clipboard: lost", result["shown"])

    def test_drops_a_long_sequence_without_an_end_and_reads_the_next_one(self):
        unterminated = "\x1b]52;c;" + "A" * (8 * 1024 * 1024)
        result = self.run_executions([[unterminated, _osc52(text="text")]])
        self.assertEqual(result["written"], ["text"])
        self.assertEqual(
            result["shown"],
            ["normalbox: dropped an OSC 52 copy that did not end within 8388608 chars"],
        )

    def test_shows_a_failed_read(self):
        result = self.run_executions([[_osc52(text="text")]], READ_FAILS="1")
        self.assertEqual(result["written"], ["text"])
        self.assertEqual(result["shown"], ["normalbox: cannot read the terminal: closed"])


class VsixTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def write(self, settings=None, *, name):
        directory = self.dir / name
        directory.mkdir()
        harness.write_vsix(directory=directory, settings={} if settings is None else settings)
        return directory / harness.VSIX_FILE_NAME

    def read_package(self, vsix):
        with zipfile.ZipFile(vsix) as archive:
            return json.loads(archive.read("extension/package.json"))

    def test_writes_the_same_bytes_for_the_same_sources(self):
        self.assertEqual(self.write(name="a").read_bytes(), self.write(name="b").read_bytes())

    def test_writes_the_same_bytes_for_the_same_settings_in_another_order(self):
        settings = {"editor.fontSize": 14, "files.exclude": {"b": True, "a": False}}
        reordered = {"files.exclude": {"a": False, "b": True}, "editor.fontSize": 14}
        self.assertEqual(
            self.write(settings, name="a").read_bytes(),
            self.write(reordered, name="b").read_bytes(),
        )

    def test_gives_the_settings_that_the_paste_needs_as_defaults(self):
        package = self.read_package(self.write(name="a"))
        self.assertEqual(
            package["contributes"].pop("configurationDefaults"),
            {
                "terminal.integrated.enableKittyKeyboardProtocol": False,
                "terminal.integrated.rightClickBehavior": "nothing",
            },
        )
        self.assertEqual(package, json.loads((harness.SOURCE_DIR / "package.json").read_bytes()))

    def test_puts_the_settings_of_the_flavor_over_the_defaults(self):
        settings = {
            "terminal.integrated.rightClickBehavior": "paste",
            "claudeCode.useTerminal": True,
        }
        package = self.read_package(self.write(settings, name="a"))
        self.assertEqual(
            package["contributes"]["configurationDefaults"],
            {
                "terminal.integrated.enableKittyKeyboardProtocol": False,
                "terminal.integrated.rightClickBehavior": "paste",
                "claudeCode.useTerminal": True,
            },
        )

    def test_manifest_names_the_extension_of_package_json(self):
        with zipfile.ZipFile(self.write(name="a")) as archive:
            names = set(archive.namelist())
            package = json.loads(archive.read("extension/package.json"))
            manifest = archive.read("extension.vsixmanifest")
        self.assertEqual(
            names,
            {
                "extension.vsixmanifest",
                "[Content_Types].xml",
                "extension/package.json",
                "extension/extension.js",
                "extension/osc52.js",
            },
        )
        namespace = {"vsx": "http://schemas.microsoft.com/developer/vsx-schema/2011"}
        identity = ElementTree.fromstring(manifest).find("vsx:Metadata/vsx:Identity", namespace)
        self.assertEqual(
            (identity.get("Id"), identity.get("Version"), identity.get("Publisher")),
            (package["name"], package["version"], package["publisher"]),
        )
        self.assertEqual(
            harness.extension_id(), f"{identity.get('Publisher')}.{identity.get('Id')}"
        )


if __name__ == "__main__":
    unittest.main()
