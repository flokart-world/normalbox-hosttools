# The feature dind

The Docker daemon of the workspace, which is called the DinD (Docker in
Docker) of the workspace. The DinD runs only while the workspace runs.

Only `trust.yaml` can enable this feature, because the host tools run a
DinD for each workspace that has the feature. `config.yaml` can request
this feature. A run stops when `config.yaml` requests this feature and
`trust.yaml` does not enable it for the workspace. This feature cannot be
the `app` of a flavor.

## Requirements on the host

The host needs a command that runs the DinD of 1 workspace. `trust.yaml`
describes the host in 2 settings of the feature in the global scope:

- `run`, which is the command.
- `root`, which is the directory in which the command creates 1 directory
  for each workspace.

["Settings"](#settings) describes the settings.

The host tools run the command with the name of the workspace as its last
argument, as the user who runs the tools. The command must do the
following:

- Create the directory `<root>/<name>`, where `<name>` is the name of the
  workspace.
- Start a Docker daemon that listens on `<root>/<name>/docker.sock`. The
  user who runs the tools must be able to read and write the socket.
- Print the line `READY` to its standard output after the daemon has
  created the socket. The line must be the only text that the command
  prints there.
- Stop the daemon and each program that the daemon started when the
  standard input of the command reaches its end. The stop must work
  without the help of the daemon, and also when the command itself has
  been killed.
- Return with the status 0 after these programs have stopped, and with
  another status when it cannot stop them.

The host must start the DinD only through this command. A start at the
boot of the host is an example of another way. A DinD that starts in
another way runs while the workspace does not run.

[dind-host.md](../dind-host.md) shows 1 way to set up the host that
meets these requirements.

## What the container gets

- `<root>/<name>` at `/run/dind`. The Unix user of the container can read
  and write the socket in the directory, because it has the UID of the
  user who runs the tools.
- `DOCKER_HOST`, which is set to `unix:///run/dind/docker.sock`.

## The egress limits

The egress limits of normalbox do not cover the containers on the DinD.
[egress.md](../egress.md) describes the limits. A program in the box
starts such a container through the socket, and the setup of the host
decides what the container reaches.
["The egress limits of `dockerbot`"](../dind-host.md#the-egress-limits-of-dockerbot)
describes a setup of the host that limits the destinations of these
containers.

## Settings

The feature accepts settings only in the global scope.

| Setting | Use |
|---|---|
| `root` | Required. The parent of the per-workspace DinD directories. |
| `run` | Required. The command that runs the DinD of a workspace while its standard input is open, as a list of arguments. |

A workspace with `dind` does not start when a setting is missing.

## The lifetime of the DinD

- The host tools start the run command before the container starts, and
  wait until the command prints the line `READY`. The wait has no time
  limit, because the command can take minutes, for example when the host
  downloads an image. An interrupt of the start, such as Ctrl+C, ends the
  wait.
- The workspace does not start when the command ends its output before
  the line, prints another line, or does not create `<root>/<name>`. The
  host tools then close the input of the command.
- The host tools close the input of the command after `stop.sh` and the
  removal of the container. The stop of the workspace fails when the
  command returns with a status other than 0, or does not return in
  120 seconds.
- The host tools do not start the DinD again when the command returns
  while the workspace runs. They give a warning, the workspace keeps
  running without a DinD, and the stop of the workspace fails.
- The DinD also stops when the supervisor of the run is killed, because
  no other process holds the input of the command. The host tools then do
  not wait until the DinD has stopped.
- The host tools do not remove the data of the DinD, such as its images
  and its volumes. The setup of the host decides whether the data stay
  until the next start.
