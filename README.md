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
capabilities, the seccomp profile and published ports. An AI that can
change the tools can therefore escape the container. Follow these rules:

- Run the tools only from a clone that no AI can write. Do not run them
  from a clone inside a workspace, such as a submodule. A clone inside a
  workspace is for development only.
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

```
bin/normalbox start|restart <dir> [--rebuild] [--open]
bin/normalbox stop|status|open <dir>
bin/normalbox forward <dir> [-c [<host-port>:]<box-port>]... [-d <host-port>]... [-D] [-l]
bin/normalbox --version
```

`--version` shows the version of the host tools.

The subcommands follow `systemctl`:

| Subcommand | Effect |
|---|---|
| `start <dir>` | Starts the workspace, and returns when the app is ready. It opens no window without `--open`. |
| `open <dir>` | Opens a window of the app of a running workspace. Returns after Chrome has started, and does not wait for the window to close. |
| `stop <dir>` | Closes the windows and cleans up, and returns when the cleanup ends. |
| `restart <dir>` | Stops the workspace if it runs, and starts it. |
| `status <dir>` | Shows whether the workspace runs. |
| `forward <dir>` | Creates and deletes the forwards of ports from the host to a running workspace. See "Forwards of ports". |

`start` does the following steps:

1. Builds the image of the workspace from `.normalbox/Dockerfile`, and
   adds the layers of the features to it.
2. Starts the containers and waits until the app responds.
3. Gives the token of the app to a Chrome profile for this workspace.

`start` forks a supervisor, which does these steps and keeps running
after `start` returns. Ctrl+C or closing the terminal during the steps
stops the start, and the supervisor cleans up. After the start, closing
the terminal does not stop the workspace. After the start, the supervisor
writes its messages to `supervisor.log` in the state directory of the
workspace, and no terminal shows them. The warnings in this README that
normalbox gives after the start, such as those of the link hook and of the
relays, are in this log. `open`, `status` and a `start` that finds the
workspace running show the number of these warnings and the last one.

The supervisor and the processes that it starts, such as Chrome, run in
the scope `normalbox-<name>.scope` of the systemd user manager.
`systemctl --user status normalbox-<name>.scope` lists them. When the last
session of the user ends, systemd stops the user manager, unless
lingering is enabled with `loginctl enable-linger`. The user manager then
sends SIGTERM to every process in the scope. The supervisor cleans up, but
Chrome and the Docker commands get the signal at the same time, so the
cleanup can fail. So keep a session open while the workspace runs, or
enable lingering.

The files of the run, such as the lock and the socket of the supervisor,
are in `$XDG_RUNTIME_DIR`. The manual page of `pam_systemd` states that
systemd removes that directory when the last session of the user ends.
The manual pages do not state that the removal waits until the user
manager has stopped, but logind of systemd v257 removes the directory
after that stop.

The scope ends when its last process exits. A process of an earlier run
can remain in it, for example after the supervisor was killed. When no
supervisor runs, `start` and `stop` stop such a scope with
`systemctl --user stop normalbox-<name>.scope`. Before the stop, they wait
up to 30 seconds, because the user manager removes the scope of a run
shortly after the run ends.

When the host or the WSL distribution stops without `stop`, normalbox
tries to clean up, but the cleanup can fail. When the host ends the
processes of normalbox before the cleanup ends, for example with a forced
stop, nothing cleans up. Then `status` reports what remains, and `stop`
removes it. `start` also removes it before the start. Chrome may also
leave the windows of the app open after the supervisor ends. Close such
a window. The link hook runs in the supervisor, so no hook handles the
links of that window.

On WSL, a bridge in Windows starts Chrome of Windows, and Windows ends that
Chrome when the bridge ends. When the standard input of the bridge ends, the
bridge asks Chrome to close, and ends Chrome when it does not exit within
10 seconds. For `wsl --shutdown`, the page "Basic commands for WSL" of the
documentation of WSL states only that the command terminates the
distributions and the virtual machine. The page does not state whether
the bridge or its standard input ends. So the windows of Chrome of Windows
can stay open after such a stop.

`open` asks the supervisor to start Chrome with a window in app mode that
shows the app. The pages of the profile stay on the app. When a new page,
such as the new window of a link or a new tab, tries to load another site,
the page closes, and an http or https URL is given to `xdg-open`.
`xdg-open` runs in a scope of its own, so a browser that it starts does
not stay in the scope of the workspace. When a page of the app tries to
load another site, the page keeps the app, and normalbox warns. Chrome
itself gives a link of another scheme, such as mailto, to the handler of
the scheme on the host. [docs/link-hook.md](docs/link-hook.md) lists the
ways in which a page can reach another site. Before `xdg-open` opens a
sign-in page that `trust.yaml` grants, normalbox relays its callback to
the container. See "Callbacks of sign-ins". Closing the last window does
not stop the workspace.

`stop` asks the supervisor to close Chrome, to stop the relays, and to
stop and remove the containers. Named volumes stay, so what the features
keep in volumes, such as the extensions and `~/.claude`, is kept. When no
supervisor runs, `stop` cleans up what a failed run left. `start` does the
same cleanup before the start.

The cleanup of the supervisor uses the `trust.yaml` that the run read at
its start. The cleanup of what a failed run left reads `trust.yaml` again.
[docs/features/dind.md](docs/features/dind.md) states what this means for
the setting `root` of the feature `dind`.

`status` exits with 0 while the workspace starts, runs or stops, and with
3 when the workspace does not run. For a running workspace, it also shows
whether the app responds, and 1 line for each forward of a port. The
supervisor checks the box every 30 seconds, and warns when it has stopped.

Options:

| Option | Subcommands | Effect |
|---|---|---|
| `--rebuild` | `start`, `restart` | Builds the images without the cache. |
| `--open` | `start`, `restart` | Opens a window of the app, as `open` does, after a start that succeeds. A `start` that finds the workspace running opens the window too. When the window does not open, the command exits with 1, and the workspace keeps running. |
| `-c`, `--create [<host-port>:]<box-port>` | `forward` | Creates a forward. |
| `-d`, `--delete <host-port>` | `forward` | Deletes the forward from the port of the host. |
| `-D`, `--delete-all` | `forward` | Deletes every forward. |
| `-l`, `--list` | `forward` | Lists the forwards after the change. |

### Forwards of ports

`forward` makes a port in the container, such as the console of a
service, reachable from the default browser of the host. The supervisor
holds the forwards until they are deleted or the workspace stops, and
`forward` returns after the change. A forward listens on `127.0.0.1` of
the host, and connects to `127.0.0.1` of the container. So it also reaches
a service that listens only on `127.0.0.1` of the container.

- `-c <host-port>:<box-port>` forwards the port of the host to the port of
  the container. `-c <box-port>` uses the same port on the host. A create
  of a forward that exists changes nothing.
- `-d <host-port>` deletes the forward from the port of the host, and
  closes its connections before `forward` returns. A delete of a port
  without a forward fails.
- `forward` applies `-D`, then each `-d`, and then each `-c`, in any order
  of the options. So `-d 8080 -c 8080:3000` moves the port 8080 of the host
  to another port of the container. A delete and a create of the same
  forward keep the forward and its connections.
- When a part of the change fails, `forward` changes nothing.
- `-l` prints each forward after the change on 1 line, such as
  `127.0.0.1:8080 -> 3000`, in the order of the ports of the host. It
  prints nothing when there is no forward.

`forward` exits with 1 when the workspace does not run, or when the change
fails. The first create of a forward in a run builds the `normalbox-sidecar`
image when the run has not built it yet. See "Callbacks of sign-ins". The
build can take minutes, and `forward` waits for it. `forward` does not show
the warnings of the supervisor. `status` and `supervisor.log` show them.

Each forward keeps a container of the `normalbox-sidecar` image in the
network of the workspace container. For each connection, the forward runs
`ncat` in that container with `docker exec`. When that container ends,
each connection of the forward fails with a warning. Then delete the
forward with `-d`, and create it again with another `forward`.

Open a forwarded port in the default browser, and not in the window of the
app. Section 8.5 of RFC 6265 states that cookies do not provide
isolation by port. So a page of the forwarded port can read the cookies of
the other ports of `127.0.0.1` in that browser. Forward a port only when
you accept this.

### Callbacks of sign-ins

A program in the container, such as Claude Code, can sign in with OAuth.
The program listens on a port in the container, and gives the sign-in
page a URL such as `http://localhost:<port>/callback`. After the user
signs in on the page in the default browser, the page sends the browser
to that URL. The browser runs on the host, so it cannot reach the port in
the container.

normalbox relays the port when the app opens a link that meets all of
the following conditions:

- The origin of the link is in a `callback_sites` entry that `trust.yaml`
  grants to the workspace.
- The query of the link holds a URL of `http` or `https` on `localhost` or
  `127.0.0.1` with a port from 20000 to 29999. All such URLs in the query
  must have the same port.
- A program in the container listens on the port.

The relay listens on `127.0.0.1` of the host on the same port, because
the sign-in page sends the browser to that port. For each connection, the
relay starts a new container from the `normalbox-sidecar` image. The new
container joins the network of the workspace container, and connects to the
port. A run with a callback site builds the image from `sidecar/Dockerfile`
before the containers start. The build pulls the newest `alpine:3` image,
and installs packages of Alpine Linux. A build reuses its cache until the
`alpine:3` image changes, so the packages are those of the last build that
did not reuse the cache. `--rebuild` builds the image without the cache,
and so installs the newest packages.

The relay closes when no program in the container listens on the port,
when a later link asks for the same port, or when the workspace stops.
normalbox warns when the relay cannot start, such as when another program
on the host uses the port.

## Grants of the host

The host decides what a workspace gets in `~/.config/normalbox/trust.yaml`
(`$XDG_CONFIG_HOME/normalbox/trust.yaml`). No AI may write this file. The
tools read it only when the current user owns it and no other user can
write it.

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
| `callback_sites` | Optional. Named lists of the origins of the pages that may send the browser to a callback in the container, such as a sign-in page. An origin must be `https://<host>` or `https://<host>:<port>` in lowercase, without the port 443. See "Callbacks of sign-ins". |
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

## Environment variables

| Variable | Use |
|---|---|
| `NORMALBOX_CHROME` | The path of Chrome. On Linux, the default is the first of `google-chrome`, `google-chrome-stable`, `chromium` and `chromium-browser` in `PATH`. In WSL, the default is Chrome under `%ProgramFiles%`, `%ProgramFiles(x86)%` or `%LOCALAPPDATA%`. |
| `NORMALBOX_PROFILE_ROOT` | WSL only. The Windows directory for the Chrome profiles, on a drive such as `C:\`. The default is `%LOCALAPPDATA%\normalbox`. |

In WSL, the tools read the variables of Windows with `cmd.exe`, start
their own `wsl.exe`, and start the window of the app through
`powershell.exe`. WSL finds the 3 programs through the `PATH` of Windows by
default. When `appendWindowsPath` is disabled, set `NORMALBOX_CHROME` and
`NORMALBOX_PROFILE_ROOT`, and add the directories of `wsl.exe` and
`powershell.exe` to `PATH`.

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
requests an upstream that `trust.yaml` does not grant to it. `features` may
name only the features whose documents state that `config.yaml` can enable
them, because an AI can write `config.yaml`. A run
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
