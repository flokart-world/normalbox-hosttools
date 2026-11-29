import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from normalbox import harness

# Runs extension.js with a fake vscode module and a fake fs.watchFile, which
# keeps the listener so that the runner runs the polls itself. The fake
# answers each message with CHOICE. The runner appends LATE_PROBLEM, runs
# POLLS polls, and prints what the extension did.
_RUNNER = """
const fs = require("fs");
const Module = require("module");
const shown = [];
const opened = [];
const watched = [];
const listeners = [];
fs.watchFile = (file, options, listener) => {
  watched.push([file, options.interval]);
  listeners.push(listener);
};
fs.unwatchFile = () => {};
const vscode = {
  Uri: {file: (path) => ({path})},
  window: {
    showErrorMessage: (message, ...items) => {
      shown.push([message, ...items]);
      return Promise.resolve(items.length ? process.env.CHOICE : undefined);
    },
    showTextDocument: async (document) => {
      opened.push(document.uri.path);
    },
  },
  workspace: {
    openTextDocument: async (uri) => {
      if (process.env.OPEN_FAILS) {
        throw new Error("no document");
      }
      return {uri};
    },
  },
};
const load = Module._load;
Module._load = (request, ...rest) => request === "vscode" ? vscode : load(request, ...rest);
const context = {subscriptions: []};
require(process.env.SCRIPT).activate(context);
if (process.env.LATE_PROBLEM) {
  fs.appendFileSync(process.env.NORMALBOX_STATUS_DIR + "/problems", process.env.LATE_PROBLEM);
}
for (let poll = 0; poll < Number(process.env.POLLS || 0); poll++) {
  listeners.forEach((listener) => listener());
}
// The messages answer through promises, so the output waits for them.
setImmediate(() => {
  context.subscriptions.forEach((item) => item.dispose());
  console.log(JSON.stringify({shown, opened, watched}));
});
"""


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
            ["node", "-e", _RUNNER], env=process_env, capture_output=True, text=True, check=True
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


class VsixTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def write(self, name):
        directory = self.dir / name
        directory.mkdir()
        harness.write_vsix(directory)
        return directory / harness.VSIX_FILE_NAME

    def test_writes_the_same_bytes_for_the_same_sources(self):
        self.assertEqual(self.write("a").read_bytes(), self.write("b").read_bytes())

    def test_manifest_names_the_extension_of_package_json(self):
        with zipfile.ZipFile(self.write("a")) as archive:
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
