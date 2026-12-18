# The feature dind

The Docker daemon of the workspace, which is called the DinD (Docker in
Docker) of the workspace. The DinD runs only while the workspace runs.

Only `trust.yaml` can enable this feature, because the host tools run a
DinD for each workspace that has the feature. `config.yaml` can request
this feature. A run stops when `config.yaml` requests this feature and
`trust.yaml` does not enable it for the workspace. This feature cannot be
the `app` of a flavor.

## Requirements on the host

The host needs a command that runs and stops the DinD of 1 workspace.
`trust.yaml` describes the host in 2 settings of the feature in the global
scope:

- `command`, which is the command.
- `root`, which is the directory in which the command creates 1 directory
  for each workspace.

["Settings"](#settings) describes the settings.

The host tools run the command as the user who runs the tools, and add 2
arguments to it. The first argument is an action, which is `run` or
`stop`. The second argument is the name of the workspace.

With the action `run`, the command must do the following:

- Create the directory `<root>/<name>`, where `<name>` is the name of the
  workspace. `<root>/<name>` must be a directory and not a symbolic link.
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

With the action `stop`, the command must do the following:

- Stop the Docker daemon of the workspace and each program that the
  daemon started. The stop must work without the help of the daemon, and
  also after the command of the action `run` has returned or has been
  killed.
- Return with the status 0 when none of these programs runs after the
  stop, which includes the case in which no daemon ran. Return with
  another status in any other case.

The host must start the DinD only through the action `run` of this
command. A start at the
boot of the host is an example of another way. A DinD that starts in
another way runs while the workspace does not run.

[dind-host.md](../dind-host.md) shows 1 way to set up the host that
meets these requirements on the command.

normalbox has no requirement on how the host isolates the DinD. A
program in the box controls the Docker daemon of the DinD through the
socket, and can for example start a privileged container on it. So what
such a program reaches on the host depends on the setup of the host, and
the user who sets up the host decides how much to isolate the DinD.
For this reason, dind-host.md is an example and not a requirement.

The feature also has requirements on the Docker daemon that runs the
container of the workspace. This daemon is not the daemon of the DinD.
The host tools give the directory of the DinD to the daemon as an open
file of their process, so the daemon must meet the following conditions:

- It runs in the PID namespace and in the mount namespace of the host
  tools.
- It can read the files of `/proc` that name the open files of the host
  tools. A daemon that runs as `root` on the host can read them.

## What the container gets

- `<root>/<name>` at `/run/dind`. The Unix user of the container can read
  and write the socket in the directory, because it has the UID of the
  user who runs the tools.
- `DOCKER_HOST`, which is set to `unix:///run/dind/docker.sock`.

The container gets the directory that `<root>/<name>` names when the
command prints the line `READY`. The host tools do not follow a symbolic
link at `<name>`. The container keeps this directory even when a user of
the host replaces `<root>/<name>` later, for example with a symbolic link
to another directory. `dockerbot` of [dind-host.md](../dind-host.md) is a
user who can replace it.

The host tools create the volume `normalbox-<name>_feature_dind_run` of
Docker for this mount before the container starts, and remove it after
they removed the container. A cleanup removes the volume that a killed
supervisor left.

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
| `root` | Required. The parent of the per-workspace DinD directories. The `path` of no workspace may overlap this directory. The directory of a workspace in it must meet the conditions of ["Paths that the box can write"](../trust.md#paths-that-the-box-can-write). |
| `command` | Required. The command that runs and stops the DinD of a workspace, as a list of arguments. The host tools add the action and the name of the workspace. |

A workspace with `dind` does not start when a setting is missing.

## The lifetime of the DinD

- The host tools start the action `run` of the command before the
  container starts, and wait until the command prints the line `READY`.
  The wait has no time limit, because the command can take minutes, for
  example when the host downloads an image. An interrupt of the start,
  such as Ctrl+C, ends the wait.
- The workspace does not start when the command ends its output before
  the line, prints another line, or does not create `<root>/<name>` as a
  directory. The host tools then close the input of the command.
- The host tools close the input of the command after `stop.sh` and the
  removal of the container. The stop of the workspace fails when the
  command returns with a status other than 0, or does not return in
  120 seconds.
- The host tools run the action `stop` after that, and in each cleanup
  of what a run left. The stop or the cleanup fails when the action
  returns with a status other than 0, or does not return in 300 seconds.
  So a `stop` or a `start` of the workspace after a stop that failed
  succeeds only when the DinD has stopped. The cleanup uses the setting
  `command`. ["Cleanup"](../supervisor.md#cleanup) states which
  `trust.yaml` each cleanup reads.
- The host tools do not start the DinD again when the command returns
  while the workspace runs. They give a warning, the workspace keeps
  running without a DinD, and the stop of the workspace fails.
- The DinD also stops when the supervisor of the run is killed, because
  no other process holds the input of the command. The host tools then do
  not wait until the DinD has stopped.
- The host tools do not remove the data of the DinD, such as its images
  and its volumes. The setup of the host decides whether the data stay
  until the next start.
