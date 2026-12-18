# Commands

```
bin/normalbox start|restart <dir> [--rebuild] [--open]
bin/normalbox stop|status|open <dir>
bin/normalbox forward <dir> [-c <host-port>[:<box-port>]]... [-d <host-port>]... [-D] [-l]
bin/normalbox --version
```

`--version` shows the version of the host tools.

`<dir>` is the directory of a workspace that `trust.yaml` registers. A
running workspace has a supervisor, which is a process on the host that
holds the containers, Chrome, the app gateway and the relays of the
workspace.
[supervisor.md](supervisor.md) describes the supervisor.

## Warnings

The supervisor writes its messages to the terminal of `start` until the
start ends, and to `supervisor.log` after that. `supervisor.log` is in the
state directory of the workspace, `$XDG_STATE_HOME/normalbox/<name>/`
(`~/.local/state/normalbox/<name>/` by default), and `<name>` is the name
of the workspace in `trust.yaml`. So no terminal shows a warning that the
supervisor gives after the start, such as a warning of the link hook, of a
relay or of a forward. The following commands show the number of such
warnings and the last one:

- `status`
- `open`
- A `start` that finds the workspace running

A command writes its own warnings and errors to the standard error.

A command shows the output of the commands of Docker that it runs, such
as the build of the image, without the control sequences that a progress
display does not need. A warning or an error shows a text that a program
in the box chose, such as a URL, as a quoted string.
[terminal-output.md](terminal-output.md) describes both.

## start

`start <dir>` starts the workspace, and returns when the app is ready. It
does the following steps:

1. Builds the image of the workspace from `.normalbox/Dockerfile`, and
   adds the layers of the features to it.
2. Starts the containers and the app gateway, and waits until the app
   responds. The box starts after the egress limits are in its network
   namespace. [egress.md](egress.md) describes the limits, and
   [app-gateway.md](app-gateway.md) describes the gateway.
3. Gives the token of the app to a Chrome profile for this workspace.

Ctrl+C or closing the terminal during these steps stops the start, and the
workspace does not start. After these steps, closing the terminal does
not stop the workspace.

When the workspace runs, `start` does not start it again, and exits with
0 without `--open`. When the workspace starts or stops in another
process, `start` fails. Before a start, `start` removes what a run that
failed left, as `stop` does.

| Option | Effect |
|---|---|
| `--rebuild` | Builds the images without the cache. For the image of the workspace, it discards the layers and the cache mounts that the earlier builds kept. |
| `--open` | Opens a window of the app, as `open` does, after a start that succeeds. A `start` that finds the workspace running opens the window too. When the window does not open, `start` exits with 1, and the workspace keeps running. |

## open

`open <dir>` opens a window of the app of a running workspace. It does
not wait for the window to close. It returns after the first window of
the workspace has appeared. When the workspace already shows a window,
it returns after Chrome has taken the request for the new window.

`open` first waits for the link hook of Chrome, as
["The first document of a window"](link-hook.md#the-first-document-of-a-window)
describes, and then for the window or for the request. It fails when 1
of the 2 waits reaches its time limit of 30 seconds.

Closing the last window does not stop the workspace. Chrome exits after
its last window closes, and the next `open` starts it again.

The window shows the app in app mode, and the pages of the profile stay
on the app. When a page tries to load another site, the page closes, and
an http or https URL is given to `xdg-open`. This holds for the window of
the app too, and not only for the new window of a link or a new tab.
Chrome itself gives a link of another scheme, such as mailto, to the
handler of the scheme on the host. [link-hook.md](link-hook.md) lists the
ways in which a page can reach another site. Before `xdg-open` opens a sign-in page that
`trust.yaml` grants, normalbox relays its callback to the container. See
["Callbacks of sign-ins"](link-hook.md#callbacks-of-sign-ins).

## stop

`stop <dir>` closes the windows of the app, stops the relays and the
forwards, and stops and removes the containers. It returns when the
cleanup ends. Named volumes stay, so what the features keep in volumes,
such as the extensions and `~/.claude`, is kept.

When no supervisor runs, `stop` removes what a run that failed left, such
as containers, sidecars, the builder of the image and files.

## restart

`restart <dir>` stops the workspace if it runs, and starts it. It accepts
the options of `start`.

## status

`status <dir>` shows whether the workspace runs. For a running workspace,
it also shows whether the app responds, the port of the app gateway,
whether Chrome runs, 1 line for each forward of a port, the warnings of
the supervisor and the path of `supervisor.log`.

For a workspace that does not run, `status` shows what a run that failed
left. See ["stop"](#stop).

The exit status tells the state of the workspace. See
["Exit statuses"](#exit-statuses).

## forward

`forward <dir>` creates and deletes the forwards of ports from the host to
a running workspace, such as for the console of a service in the
container. The supervisor holds the forwards until they are deleted or
the workspace stops, and `forward` returns after the change. A forward
listens on `127.0.0.1` of the host, and connects to `127.0.0.1` of the
container. So it also reaches a service that listens only on `127.0.0.1`
of the container.

| Option | Effect |
|---|---|
| `-c`, `--create <host-port>[:<box-port>]` | Creates a forward from the port of the host to the port of the container. Without `<box-port>`, the forward uses the same port in the container. A create of a forward that exists changes nothing. |
| `-d`, `--delete <host-port>` | Deletes the forward from the port of the host, and closes its connections before `forward` returns. A delete of a port without a forward fails. |
| `-D`, `--delete-all` | Deletes every forward. |
| `-l`, `--list` | Prints each forward after the change on 1 line, such as `127.0.0.1:8080 -> 3000`, in the order of the ports of the host. Prints nothing when there is no forward. |

`forward` applies `-D`, then each `-d`, and then each `-c`, in any order
of the options. So `-d 8080 -c 8080:3000` moves the port 8080 of the host
to another port of the container. A delete and a create of the same
forward keep the forward and its connections. When a part of the change
fails, `forward` changes nothing.

`forward` exits with 1 when the workspace does not run, or when the change
fails. The first create of a forward in a run builds the
`normalbox-sidecar` image when the run has not built it yet. See
["The image"](sidecar.md#the-image).

A forward reaches the container through a sidecar. When the sidecar of a
forward ends, for example because a program on the host removed its
container, each connection of the forward fails with a warning. The
forward then works again only after it is deleted with `-d` and created
again.

Every program on the host can connect to a forwarded port, and so can
every page that a browser on the host shows. A port must be forwarded only
when the service on the port may be reached in this way.

A forward of a port that serves web pages has another risk. A program
in the box can make the default browser load a page from the port.
["Accepted risks"](design.md#accepted-risks) lists what that page can do
with the cookies of the other services on `127.0.0.1` and on `localhost`.
So such a port must be forwarded only when the default browser keeps no
sign-in of another service on these host names.

## Exit statuses

| Status | Meaning |
|---|---|
| 0 | The command succeeded. `status` also exits with 0 while the workspace starts, runs or stops. |
| 1 | The command failed. The command writes the error to the standard error. |
| 3 | `status` found that the workspace does not run. The init scripts of the Linux Standard Base use 3 for a program that does not run. |
| 128 + signum | A signal stopped the command. signum is the number of the signal, such as 2 of `SIGINT`, which Ctrl+C sends, or 15 of `SIGTERM`. During the steps of a `start`, `SIGINT`, `SIGHUP` and `SIGTERM` all stop the start with 130, which is 128 plus the number of `SIGINT`. |

## Environment variables

| Variable | Use |
|---|---|
| `NORMALBOX_CHROME` | The path of Chrome. On Linux, the default is the first of `google-chrome`, `google-chrome-stable`, `chromium` and `chromium-browser` in `PATH`. In WSL, the default is Chrome under `%ProgramFiles%`, `%ProgramFiles(x86)%` or `%LOCALAPPDATA%`. |
| `NORMALBOX_PROFILE_ROOT` | WSL only. The Windows directory for the Chrome profiles, on a drive such as `C:\`. The default is `%LOCALAPPDATA%\normalbox`. |

In WSL, the tools read the variables of Windows with `cmd.exe`, start
their own `wsl.exe`, and start the window of the app through
`powershell.exe`. WSL finds the 3 programs through the `PATH` of Windows by
default. When `appendWindowsPath` is disabled, `NORMALBOX_CHROME` and
`NORMALBOX_PROFILE_ROOT` must be set, and `PATH` must include the
directories of `wsl.exe` and `powershell.exe`.

## The configuration of the Docker client

normalbox runs `docker` with a configuration that normalbox writes, and
not with the configuration of your Docker client, so that no setting of
your configuration reaches the box. Only the command that reads the
address of the daemon from your current Docker context runs with your
configuration. The following facts hold for the other `docker` commands
of normalbox:

- They use the daemon at the address of your current Docker context.
  They do not use the other settings of the context, such as its TLS
  certificates.
- They pull each image without the credentials of a registry that your
  configuration holds, such as the credentials that `docker login`
  stores.
- No container and no build gets the `proxies` of your `config.json`.
- They find a plugin, such as Docker Compose, only in the directories of
  the system, such as `/usr/libexec/docker/cli-plugins`, and not in
  `~/.docker/cli-plugins`.
- No other setting of your `config.json` changes them.

normalbox sets the environment variables `DOCKER_CONFIG` and
`DOCKER_HOST` and removes the variable `DOCKER_CONTEXT` for the `docker`
commands that run with the configuration of normalbox. `docker` gets
every other environment variable of the shell in which you run
normalbox. These variables include each variable that a future release
of Docker adds. normalbox does not examine these variables. Any of them
can therefore change what the list of this section states about the
commands. For example, `docker` pulls an image with the credentials in
the variable `DOCKER_AUTH_CONFIG` when the variable is set
(`GetCredentialsStore` in `cli/config/configfile/file.go` of Docker CLI
v29.10.2).
