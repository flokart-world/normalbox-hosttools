# The feature vscode

VS Code as `code serve-web`.

Only `trust.yaml` can enable this feature. This feature can be the `app`
of a flavor.

## What the container gets

- The CLI of VS Code, and the harness, which is the extension that
  normalbox installs in the server of VS Code.
- The extensions that the integrations add, and the extensions in
  `extensions` of the flavor. The server installs them when it starts.
- The volumes `~/.vscode/cli` and `~/.vscode-server`.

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
| `terminal.integrated.enableKittyKeyboardProtocol: false` | When Claude Code turns on the kitty keyboard protocol, the terminal sends `Ctrl+Shift+V` and `Shift+Insert` to Claude Code as keys, and does not paste (VS Code 1.148.0, Claude Code 2.1.332). Without the protocol, `Shift+Enter` does not insert a new line, so use `Alt+Enter`. |
| `terminal.integrated.rightClickBehavior: nothing` | A paste with the right button reads the clipboard with `navigator.clipboard.readText` (VS Code 1.148.0). normalbox starts Chrome with `--deny-permission-prompts`, so Chrome denies that permission. |
