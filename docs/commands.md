# Commands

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
| `status <dir>` | Shows whether the workspace runs. See "Exit statuses". |
| `forward <dir>` | Creates and deletes the forwards of ports from the host to a running workspace. See "Forwards of ports". |

`start` does the following steps:

1. Builds the image of the workspace from `.normalbox/Dockerfile`, and
   adds the layers of the features to it.
2. Starts the containers and waits until the app responds.
3. Gives the token of the app to a Chrome profile for this workspace.

`start` forks a supervisor, which does these steps and keeps running after
`start` returns. Ctrl+C or closing the terminal during the steps stops the
start, and the supervisor cleans up. After the start, closing the terminal
does not stop the workspace. After the start, the supervisor writes its
messages to `supervisor.log` in the state directory of the workspace, and
no terminal shows them. The warnings that normalbox gives after the start,
such as those of the link hook and of the relays, are in this log. `open`,
`status` and a `start` that finds the workspace running show the number of
these warnings and the last one.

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
the scheme on the host. [link-hook.md](link-hook.md) lists the ways in
which a page can reach another site. Before `xdg-open` opens a sign-in
page that `trust.yaml` grants, normalbox relays its callback to the
container. See "Callbacks of sign-ins". Closing the last window does not
stop the workspace.

`stop` asks the supervisor to close Chrome, to stop the relays, and to
stop and remove the containers. Named volumes stay, so what the features
keep in volumes, such as the extensions and `~/.claude`, is kept. When no
supervisor runs, `stop` cleans up what a failed run left. `start` does the
same cleanup before the start.

The cleanup of the supervisor uses the `trust.yaml` that the run read at
its start. The cleanup of what a failed run left reads `trust.yaml` again.
[features/dind.md](features/dind.md) states what this means for the
setting `root` of the feature `dind`.

For a running workspace, `status` also shows whether the app responds,
and 1 line for each forward of a port. The supervisor checks the box
every 30 seconds, and warns when it has stopped.

Options:

| Option | Subcommands | Effect |
|---|---|---|
| `--rebuild` | `start`, `restart` | Builds the images without the cache. |
| `--open` | `start`, `restart` | Opens a window of the app, as `open` does, after a start that succeeds. A `start` that finds the workspace running opens the window too. When the window does not open, the command exits with 1, and the workspace keeps running. |

## Forwards of ports

`forward` makes a port in the container, such as the console of a
service, reachable from the default browser of the host. The supervisor
holds the forwards until they are deleted or the workspace stops, and
`forward` returns after the change. A forward listens on `127.0.0.1` of
the host, and connects to `127.0.0.1` of the container. So it also reaches
a service that listens only on `127.0.0.1` of the container.

- `-c`, `--create [<host-port>:]<box-port>` creates a forward from the
  port of the host to the port of the container. Without `<host-port>`, the
  forward uses the same port on the host. A create of a forward that exists
  changes nothing.
- `-d`, `--delete <host-port>` deletes the forward from the port of the
  host, and closes its connections before `forward` returns. A delete of a
  port without a forward fails.
- `-D`, `--delete-all` deletes every forward.
- `forward` applies `-D`, then each `-d`, and then each `-c`, in any order
  of the options. So `-d 8080 -c 8080:3000` moves the port 8080 of the host
  to another port of the container. A delete and a create of the same
  forward keep the forward and its connections.
- When a part of the change fails, `forward` changes nothing.
- `-l`, `--list` prints each forward after the change on 1 line, such as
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
each connection of the forward fails with a warning. The forward then
works again only after it is deleted with `-d` and created again with
another `forward`.

A forwarded port must be opened in the default browser, and not in the
window of the app. Section 8.5 of RFC 6265 states that cookies do not provide
isolation by port. So a page of the forwarded port can read the cookies of
the other ports of `127.0.0.1` in that browser. A port must be forwarded
only when the user accepts this.

## Callbacks of sign-ins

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

## Exit statuses

| Status | Meaning |
|---|---|
| 0 | The command succeeded. `status` also exits with 0 while the workspace starts, runs or stops. |
| 1 | The command failed. The command writes the error to the standard error. |
| 3 | `status` found that the workspace does not run. `systemctl status` returns the same exit status for a unit that does not run. |
| 130 | An interrupt, such as `Ctrl+C`, stopped the command. 130 is 128 plus 2, the signal number of `SIGINT`. A shell reports this status for a command that `SIGINT` stopped. |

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
