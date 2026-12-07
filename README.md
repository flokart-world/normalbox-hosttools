# normalbox-hosttools

The host tools of normalbox.

normalbox runs the programs of a workspace, such as an AI agent, and an
app in 1 container, which is called the box. The app is the program that
the user operates in a browser window on the host, such as VS Code
(`code serve-web`). The app therefore reaches the host only through the
browser, which treats the page as untrusted.

normalbox is named after the normal suit of the Universal Century, the
timeline in which the TV anime *Mobile Suit Gundam* (Nippon Sunrise, 1979)
is set. The normal suit protects its wearer in vacuum. In the same way,
normalbox protects a user who works in a hostile environment, which is a
container where programs that the user does not trust run, such as an AI
agent. The programs work in the container as in a normal development
environment. The name does not mean that the container is not isolated.

[docs/design.md](docs/design.md) describes the threat model, the risks
that normalbox accepts, and the alternatives that it did not take.

## Where to run the tools

The tools decide the settings of the container, such as mounts,
capabilities, the seccomp profile and published ports. An attacker in the
box who can change the tools can therefore escape the container. Follow
these rules:

- Run the tools only from a clone that no program in a box can write. Do
  not run them from a clone inside a workspace, such as a submodule. A
  clone inside a workspace is for development only.
- Update the clone on the host only after a person reviews the diff.
- Do not run a file of a workspace on the host. The tools read
  `.normalbox/config.yaml` of a workspace only as data, and they
  validate it.

## Supported platforms

- Linux, including WSL2 on Windows.

normalbox does not use a virtual machine, so it does not need KVM. The
containers share the kernel of the host.

## Requirements on the host

- Python 3.11 or later with PyYAML (`python3-yaml` on Debian and Ubuntu).
- systemd with the user manager, and the session bus of the user
  (`dbus-user-session` on Debian and Ubuntu). A host without systemd is
  not supported, and in WSL, systemd must be enabled.
- Docker Engine with the Compose and Buildx plugins. The containers run
  on this daemon without privileges.
- Chrome or Chromium. In WSL, the tools start Chrome of Windows, and start
  the window of the app through `powershell.exe`.
- In WSL, `wsl.exe` and `setpriv` of util-linux. The tools start a
  `wsl.exe` of their own, so that the window of the app stays open after
  the terminal that ran `start` closes.
- `xdg-open` that opens your default browser. Without it, a site that a
  new window or a new tab of the app tries to load is not opened.
- For a workspace with the feature `dind`, a Docker daemon that runs for
  each workspace. See [docs/features/dind.md](docs/features/dind.md).

## Usage

[docs/commands.md](docs/commands.md) describes the subcommands, the options
and the environment variables.

## Grants of the host

The host decides what a workspace gets in `~/.config/normalbox/trust.yaml`
(`$XDG_CONFIG_HOME/normalbox/trust.yaml`). No program in a box may write
this file. The tools read it only when the current user owns it and no
other user can write it.

```yaml
home: /home/me/normalbox-home   # shared files of the user
configurations:                 # settings of the features for the whole host
  dind:
    root: /run/dockerbot        # parent of the per-workspace dind directories
  git:
    system:                     # /etc/gitconfig of the container
      user.name: AI of Example
      user.email: ai@example.com
  ssh:
    agents:
      ai: /run/user/1000/ssh-agent-ai.sock
flavors:
  default:
    app: vscode
    features: [dind, git, ssh]
    configurations:             # settings of the features for the flavor
      ssh:
        agent: ai
      vscode:
        features: [claude]      # features that vscode integrates
upstreams:
  gitlab:
    type: bearer
    url: https://gitlab.example.com
    secret: ~/.config/normalbox/secrets/gitlab
callback_sites:
  # The sign-in pages that Claude Code 2.1.332 opens
  claude-code: [https://claude.com, https://platform.claude.com]
workspaces:
  my-project:
    path: /home/me/src/my-project
    upstreams: [gitlab]
    callback_sites: [claude-code]
```

| Key | Use |
|---|---|
| `home` | Optional. A directory with the files of the user that the feature `claude` shares with the container. See [docs/features/claude.md](docs/features/claude.md). |
| `configurations` | Optional. The settings of the features in the global scope, which is the whole host, by the name of the feature. See "Features" and "Settings of the features". |
| `flavors` | Named flavors. A flavor is a set of an app, features and their settings. See "Flavors". |
| `upstreams` | Optional. Named services that the credential proxy relays to. The only `type` is `bearer`, which adds `Authorization: Bearer <secret>`. `secret` is a file with the secret on 1 line, which only the current user can read. The container gets a token for the proxy, not the secret. |
| `callback_sites` | Optional. Named lists of the origins of the pages that may send the browser to a callback in the container, such as a sign-in page. An origin must be `https://<host>` or `https://<host>:<port>` in lowercase, without the port 443. See "Callbacks of sign-ins" in [docs/commands.md](docs/commands.md). |
| `workspaces` | The registered workspaces. `path` must be the real path of the directory. `upstreams` and `callback_sites` name the entries above that the workspace may use. `flavor` names the flavor of the workspace. A workspace without `flavor` uses the flavor `default`, and `flavors` must then define it. |

A name in the file must be a lowercase RFC 1123 label: 1 to 63 lowercase
letters, digits and `-`, with no `-` at the start or the end. A path must
be absolute, and `~` is expanded.

A subcommand accepts `<dir>` only when the real path of `<dir>` is the
`path` of a workspace. The workspace takes its name from this
registration.

### Features

A feature is a unit of what normalbox adds to a workspace. The tools have
the following features. The document of each feature states which files
can enable the feature, whether the feature can be the app of a flavor,
what the container gets, and the settings of the feature.

| Feature | Effect |
|---|---|
| [`vscode`](docs/features/vscode.md) | VS Code as `code serve-web`. |
| [`claude`](docs/features/claude.md) | Claude Code. |
| [`dind`](docs/features/dind.md) | The Docker daemon that the host runs for the workspace. |
| [`ssh`](docs/features/ssh.md) | The ssh-agent that the flavor names. |
| [`git`](docs/features/git.md) | The system configuration of git. |

Each workspace has volumes of its own.

### Flavors

A flavor has the following keys:

| Key | Use |
|---|---|
| `app` | Required. The feature whose program the window that `open` opens shows. The feature must be one that can be the app. |
| `features` | Optional. The features that the flavor enables. |
| `configurations` | Optional. The settings of the features in the flavor scope, by the name of the feature. See "Settings of the features". |

A workspace gets the following features:

- The app of its flavor.
- The features in `features` of its flavor.
- The features in `configurations.vscode.features` of its flavor. These
  features also get their integrations with `vscode`.
- The features in `features` of `config.yaml`.

normalbox does not choose an app or a feature for you, so it has no
built-in flavor.

A flavor can reuse the keys of another flavor with the anchors, the
aliases and the merge keys of YAML. A merge key merges only the keys at
its own level, and does not merge the mappings under them. So give each
level an anchor to change a deeper value. A merge key cannot
merge lists, so write the whole list to add an item to it. The following
flavor `rust` adds an extension to the flavor `default`:

```yaml
flavors:
  default: &default
    app: vscode
    features: [dind, git, ssh]
    configurations: &default-configurations
      ssh:
        agent: ai
      vscode: &default-vscode
        features: [claude]
        settings:
          claudeCode.useTerminal: true
  rust:
    <<: *default
    configurations:
      <<: *default-configurations
      vscode:
        <<: *default-vscode
        extensions: [rust-lang.rust-analyzer]
workspaces:
  my-project:
    path: /home/me/src/my-project
    flavor: rust
```

### Settings of the features

`configurations` at the top level of `trust.yaml` holds the settings in
the global scope, which is the whole host. `configurations` of a flavor
holds the settings in the flavor scope. Each feature defines the scopes
in which it accepts settings, and how it uses the settings of the 2
scopes. Both scopes follow these rules:

- An entry with a name that is not a feature of the tools is ignored.
- An entry of a feature that accepts no settings in the scope is an
  error.
- An entry of a feature that no workspace enables is checked, but has no
  effect. So you can remove a feature from `features` and keep its
  settings.
- A key in an entry that the feature does not define is an error.

The document of each feature lists the settings that the feature accepts
in each scope.

## Files of a workspace

The workspace keeps these files in `.normalbox/`. The tools copy
`.normalbox/` without following symbolic links, and build the image from
the copy. An entry that is a symbolic link, or that is neither a regular
file nor a directory, stops the run. The copy has limits on its size, its
number of entries and its depth, and the error names the limit that the
run exceeds. `config.yaml` must not be a symbolic link either.

| File | Use |
|---|---|
| `Dockerfile` | The image of the workspace. The copy of `.normalbox/` is the build context. The image must contain `bash`, `curl`, `sha256sum`, `tar`, `id` and `install`, and the Unix user of the container that `config.yaml` names. That Unix user must have the uid of the Unix user of the host. The build gets the uid and the gid of the Unix user of the host as the build args `HOST_UID` and `HOST_GID`. |
| `config.yaml` | The settings that the workspace requests. |
| `start.sh` | Optional. Runs in the container after the app starts. |
| `stop.sh` | Optional. Runs in the container during the cleanup, when the container still runs, before the tools stop what the features leave, such as the containers that remain on the dind. Use it to stop the services that the workspace started, such as the services on the dind. |

`config.yaml` accepts only these keys:

```yaml
user: vscode            # the Unix user of the container
env:                    # variables of the container, as quoted strings
  DATABASE_URL: "postgres://localhost:5432/db"
  GITLAB_TOKEN:         # the token of the credential proxy
    from: proxy_token
features: [dind]        # features that the workspace requests
upstreams: [gitlab]     # upstreams of the credential proxy
```

A request in `config.yaml` grants nothing. A run stops when the workspace
requests an upstream that `trust.yaml` does not grant to it. `features`
may name only the features whose documents state that `config.yaml` can
enable them, because an attacker in the box can write `config.yaml`. A run
stops when `features` names another feature, even when `trust.yaml`
enables it for the workspace. `config.yaml` holds no settings of the
features. A feature in `features` gets its settings from `trust.yaml`, in
the scopes that the feature accepts.

## Tests and checks

```
python3 -m unittest discover -s tests -t .
uvx ruff check . && uvx ruff format --check .
uvx --from shellcheck-py shellcheck image/entrypoint.sh image/features/vscode/app.sh \
    tests/systemd/run.sh
```

The tests of the scopes of the systemd user manager need
`NORMALBOX_SYSTEMD_TESTS=1`, the user manager and the session bus. Each
test uses a scope with a name of its own. `tests/systemd/run.sh` runs
these tests in a container that runs systemd. Then it checks that the end
of the last session of a user sends SIGTERM to a process in such a scope.
The script needs a Docker daemon that can run a privileged container.

```
env NORMALBOX_SYSTEMD_TESTS=1 python3 -m unittest tests.test_user_scopes tests.test_link_hook
tests/systemd/run.sh
```

The tests of the bridge in `windows/` need `NORMALBOX_WINDOWS_TEST`. The
tests do the same steps in each mode. The mode selects the commands of
the steps, the directory where they run, and whether the test of the
handle list runs. The tests fail when the variable is not set or when a tool
of the mode is missing.

| Mode | Compiler of C# 5 | Runner of programs | PowerShell |
|---|---|---|---|
| `native` (WSL) | `csc.exe` of .NET Framework 4 | Windows | `powershell.exe` |
| `compat` | `mcs` | `wine` with Wine Mono | `pwsh` |

`skip` skips the tests of the bridge. Wine 10.0 ignored the handle list, so
`compat` skips the test of the list.

```
env NORMALBOX_WINDOWS_TEST=native python3 -m unittest tests.test_chrome_bridge_on_windows
```
