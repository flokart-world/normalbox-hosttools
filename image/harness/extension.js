const fs = require("fs");
const path = require("path");
const vscode = require("vscode");
const { watchOsc52Copies } = require("./osc52");

// The file grows while the extension runs, because the start script can
// fail after the window opens.
const POLL_INTERVAL_IN_MS = 2000;
const SHOW_LOG = "Show log";

// Shows each problem that the entrypoint of the box writes, because the
// person works in the editor and does not read the log of the container.
function watchProblems(context) {
  // The entrypoint sets the variable and creates the files before it starts
  // the editor, so a missing variable or file is a broken box and is shown.
  const statusDir = process.env.NORMALBOX_STATUS_DIR;
  if (!statusDir) {
    vscode.window.showErrorMessage("normalbox: NORMALBOX_STATUS_DIR is not set");
    return;
  }
  const problemsFile = path.join(statusDir, "problems");
  const logUri = vscode.Uri.file(path.join(statusDir, "start.log"));
  let shownCount = 0;
  let readFailed = false;

  async function showLog() {
    const document = await vscode.workspace.openTextDocument(logUri);
    await vscode.window.showTextDocument(document);
  }

  function showNewProblems() {
    let lines;
    try {
      lines = fs.readFileSync(problemsFile, "utf8").split("\n").filter((line) => line !== "");
    } catch (error) {
      // The poll calls this again, and 1 message is enough.
      if (!readFailed) {
        readFailed = true;
        vscode.window.showErrorMessage(`normalbox: cannot read ${problemsFile}: ${error.message}`);
      }
      return;
    }
    for (const line of lines.slice(shownCount)) {
      vscode.window
        .showErrorMessage(`normalbox: ${line}`, SHOW_LOG)
        .then((choice) => (choice === SHOW_LOG ? showLog() : undefined))
        // The API gives a Thenable, which has no catch.
        .then(undefined, (error) => {
          vscode.window.showErrorMessage(`normalbox: cannot open the log: ${error.message}`);
        });
    }
    shownCount = lines.length;
  }

  showNewProblems();
  fs.watchFile(problemsFile, { interval: POLL_INTERVAL_IN_MS }, showNewProblems);
  context.subscriptions.push({ dispose: () => fs.unwatchFile(problemsFile, showNewProblems) });
}

function activate(context) {
  watchOsc52Copies(context);
  watchProblems(context);
}

module.exports = { activate };
