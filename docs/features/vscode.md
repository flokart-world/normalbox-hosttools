# The feature vscode

VS Code as `code serve-web`.

Only `trust.yaml` can enable this feature. This feature can be the `app`
of a flavor.

## What the container gets

- The CLI of VS Code.
- The harness, which is the extension that normalbox installs in VS
  Code. ["The harness"](#the-harness) describes it.
- The extensions that the integrations add, and the extensions in
  `extensions` of the flavor. The server installs them when it starts.
- The volumes `~/.vscode/cli` and `~/.vscode-server`.

The UI of VS Code is in English. The tools install no language pack,
because a language pack can fail to match the release of the server.

## The harness

The harness is the extension that normalbox installs in the server of
VS Code. It does the following things:

- Writes to the clipboard the text that a program in the terminal sends
  with OSC 52. The terminal of `serve-web` keeps that text only in memory
  (https://github.com/microsoft/vscode/issues/318254).
- Removes the bindings of `Ctrl+V`, `Ctrl+Shift+V` and `Shift+Insert` in
  the terminal, so that these keys paste through the paste event of the
  browser. The paste command of the terminal reads the clipboard with
  `navigator.clipboard.readText` (VS Code 1.148.0). normalbox starts
  Chrome with `--deny-permission-prompts`, so Chrome denies that
  permission.
- Shows each problem that the entrypoint of the box reports, in a message
  of VS Code.

The harness gets the output of the terminal only through the shell
integration of VS Code. With VS Code 1.149.0, the harness can miss the
output that comes with the start of a command, so a command that ends
immediately can lose its copy. A copy in Claude Code comes from an action
of the user after Claude Code has started, so the loss does not affect it.

## Settings

The feature accepts settings only in the flavor scope.

| Setting | Use |
|---|---|
| `features` | The features that `vscode` integrates. These features are also enabled. The integration of `claude` with `vscode` adds the extension of Claude Code. |
| `extensions` | The IDs of the extensions of the marketplace that no integration installs. |
| `settings` | The settings of VS Code that apply until you change them in VS Code. |

The names of the settings in `settings` are defined by VS Code. The tools
check only that each value can be written as JSON, so a misspelled name is
not reported.

The tools set the following defaults. A value in `settings` replaces the
default of the same name.

| Default | Reason |
|---|---|
| `terminal.integrated.enableKittyKeyboardProtocol: false` | When Claude Code turns on the kitty keyboard protocol, the terminal sends `Ctrl+Shift+V` and `Shift+Insert` to Claude Code as keys, and does not paste (VS Code 1.149.0, Claude Code 2.1.337). Without the protocol, `Shift+Enter` does not insert a new line, so use `Alt+Enter`. |
| `terminal.integrated.rightClickBehavior: nothing` | A paste with the right button reads the clipboard with `navigator.clipboard.readText` (VS Code 1.148.0). normalbox starts Chrome with `--deny-permission-prompts`, so Chrome denies that permission. |
