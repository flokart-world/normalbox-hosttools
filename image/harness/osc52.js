// XXX: In serve-web, the terminal keeps the text that a program sends with
// OSC 52 in memory only (https://github.com/microsoft/vscode/issues/318254).
// So this module reads the output of the terminal and writes the text of
// OSC 52 to the clipboard itself, for a copy such as that of Claude Code.
// Remove this module when that issue is fixed.
const vscode = require("vscode");

const OSC52_PREFIX = "\x1b]52;";
const BEL = "\x07";
const ST = "\x1b\\";
// A sequence that does not end is dropped at this size. Otherwise output
// that contains the prefix by chance, such as a binary file printed with cat,
// would make the harness keep all later output of a long run such as
// Claude Code.
const MAX_PENDING_LENGTH = 8 * 1024 * 1024;

function findTerminator(text, from) {
  const belIndex = text.indexOf(BEL, from);
  const stIndex = text.indexOf(ST, from);
  if (belIndex < 0 && stIndex < 0) {
    return null;
  } else if (stIndex < 0 || (belIndex >= 0 && belIndex < stIndex)) {
    return { index: belIndex, length: BEL.length };
  } else {
    return { index: stIndex, length: ST.length };
  }
}

// Returns the end of `text` that can be the start of the prefix, so that a
// prefix split between 2 chunks is found.
function findPartialPrefixAtEnd(text) {
  for (let length = OSC52_PREFIX.length - 1; length > 0; length--) {
    if (text.endsWith(OSC52_PREFIX.slice(0, length))) {
      return text.slice(-length);
    }
  }
  return "";
}

// Returns a function that takes the chunks of the output of 1 execution in
// order. It calls `onSequence` with the body of each OSC 52 sequence, and
// `onDrop` when it drops a sequence at MAX_PENDING_LENGTH. The editor sends
// the output in chunks, so a sequence can start in 1 chunk and end in a
// later one.
function createOsc52Parser(onSequence, onDrop) {
  let pending = "";

  return (chunk) => {
    let text = pending + chunk;
    pending = "";
    for (;;) {
      const start = text.indexOf(OSC52_PREFIX);
      if (start < 0) {
        pending = findPartialPrefixAtEnd(text);
        return;
      }
      const bodyStart = start + OSC52_PREFIX.length;
      const terminator = findTerminator(text, bodyStart);
      if (terminator === null) {
        pending = text.slice(start);
        if (pending.length > MAX_PENDING_LENGTH) {
          pending = "";
          onDrop();
        }
        return;
      }
      onSequence(text.slice(bodyStart, terminator.index));
      text = text.slice(terminator.index + terminator.length);
    }
  };
}

// Writes the text of the body `Pc;Pd` of OSC 52 to the clipboard. The
// browser has 1 clipboard, so the selection parameter Pc is not used.
// NOTE: A copy that the browser refuses is not shown. On VS Code 1.149.0,
// the clipboard service of the workbench catches the refusal
// (https://github.com/microsoft/vscode/blob/fd90a6deb021003d28f232fd2199a70348aa3d28/src/vs/platform/clipboard/browser/clipboardService.ts#L160-L171),
// so the promise of writeText resolves.
function writeOsc52ToClipboard(body) {
  const separator = body.indexOf(";");
  // A body without Pc is not a valid OSC 52 sequence.
  const data = separator < 0 ? null : body.slice(separator + 1);
  // A query asks for the content of the clipboard, and the box must not
  // read the clipboard of the host.
  if (data !== null && data !== "?") {
    const text = Buffer.from(data, "base64").toString("utf8");
    // The API gives a Thenable, which has no catch.
    vscode.env.clipboard.writeText(text).then(undefined, (error) => {
      vscode.window.showErrorMessage(`normalbox: cannot write the clipboard: ${error.message}`);
    });
  }
}

async function copyOsc52FromStream(stream) {
  const feed = createOsc52Parser(writeOsc52ToClipboard, () => {
    vscode.window.showErrorMessage(
      `normalbox: dropped an OSC 52 copy that did not end within ${MAX_PENDING_LENGTH} chars`,
    );
  });
  for await (const chunk of stream) {
    feed(chunk);
  }
}

// Watches the output of each shell execution for OSC 52. The extension API
// gives the output of a terminal only as the output of a shell execution, so
// this needs shell integration.
function watchOsc52Copies(context) {
  context.subscriptions.push(
    vscode.window.onDidStartTerminalShellExecution((event) => {
      // execution.read() gives only the output that comes after its first
      // call, so it is called before any await.
      // NOTE: On VS Code 1.149.0, the output that comes with the start of an
      // execution can be lost although read() is called before any await.
      // So a command that ends immediately can lose its copy. The stable
      // API of that version gives the output of an execution only through
      // read() (TerminalShellExecution,
      // https://github.com/microsoft/vscode/blob/fd90a6deb021003d28f232fd2199a70348aa3d28/src/vscode-dts/vscode.d.ts#L7947),
      // so this module cannot avoid the loss. A copy in Claude Code is an
      // action of the person after the start, so the loss does not affect
      // it.
      const stream = event.execution.read();
      copyOsc52FromStream(stream).catch((error) => {
        vscode.window.showErrorMessage(`normalbox: cannot read the terminal: ${error.message}`);
      });
    }),
  );
}

module.exports = { watchOsc52Copies };
