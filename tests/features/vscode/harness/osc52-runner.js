const Module = require("module");
const written = [];
const shown = [];
let startListener;
const vscode = {
  Uri: {file: (path) => ({path})},
  env: {
    clipboard: {
      writeText: (text) => {
        if (process.env.WRITE_FAILS) {
          return Promise.reject(new Error("lost"));
        }
        written.push(text);
        return Promise.resolve();
      },
    },
  },
  window: {
    onDidStartTerminalShellExecution: (listener) => {
      startListener = listener;
      return {dispose: () => {}};
    },
    showErrorMessage: (message) => {
      shown.push(message);
      return Promise.resolve(undefined);
    },
  },
};
const load = Module._load;
Module._load = (request, ...rest) => request === "vscode" ? vscode : load(request, ...rest);
const context = {subscriptions: []};
require(process.env.SCRIPT).activate(context);
const fs = require("fs");
// The output chunks come in a file, because they can exceed the size limit of
// an environment variable.
const executions = JSON.parse(fs.readFileSync(process.env.EXECUTIONS_FILE, "utf8"));
const reads = executions.map((chunks) => new Promise((resolve) => {
  startListener({
    execution: {
      read: () => (async function* () {
        for (const chunk of chunks) {
          yield chunk;
        }
        resolve();
        if (process.env.READ_FAILS) {
          throw new Error("closed");
        }
      })(),
    },
  });
}));
// The watch of the problems file keeps node running until it is disposed.
Promise.all(reads).then(() => setImmediate(() => {
  context.subscriptions.forEach((item) => item.dispose());
  console.log(JSON.stringify({written, shown}));
}));
