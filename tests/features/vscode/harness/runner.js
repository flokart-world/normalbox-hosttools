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
    onDidStartTerminalShellExecution: () => ({dispose: () => {}}),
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
