# The feature dind

The Docker daemon that the host runs for the workspace, which is called
the DinD (Docker in Docker) of the workspace.

`trust.yaml` and `config.yaml` can enable this feature. The host decides
whether the DinD of a workspace runs, so `config.yaml` cannot give a
workspace a DinD that the host does not run. This feature cannot be
the `app` of a flavor.

## Requirements on the host

The host runs a Docker daemon for each workspace. The daemon must listen
on `<root>/<name>/docker.sock`, where `<root>` is the setting `root` and
`<name>` is the name of the workspace. The user who runs the tools must be
able to read and write the socket. The Unix user of the container gets the
same access, because it has the UID of that user.

The daemon must run with `live-restore` disabled, so that the containers
on the daemon stop when the daemon stops.

[dind-host.md](../dind-host.md) shows 1 way to set up the host that
meets these requirements.

## What the container gets

- `<root>/<name>` at `/run/dind`.
- `DOCKER_HOST`, which is set to `unix:///run/dind/docker.sock`.

A workspace does not start when `<root>/<name>` does not exist.

Each cleanup of the workspace stops the containers that remain on the
DinD, after `stop.sh`.

## The egress limits

The egress limits of normalbox do not cover the containers on the DinD.
[egress.md](../egress.md) describes the limits. A program in the box
starts such a container through the socket, and the setup of the host
decides what the container reaches.
["The egress limits of `dockerbot`"](../dind-host.md#the-egress-limits-of-dockerbot)
describes a setup of the host that limits the destinations of these
containers.

## When the cleanup cannot reach the DinD

The cleanup fails when it cannot reach the DinD through the socket. This
happens in the following cases:

- The DinD does not run, because the host has not started it or because
  it has failed.
- The DinD has started, but it has not created the socket yet.
- The path of the socket is not a socket. The box mounts the directory of
  the socket with write access, so a program in the box can remove the
  socket, or put a symbolic link in its place, when the Unix user of the
  container can write the directory. A missing socket therefore does not
  show that the DinD has stopped. A restart of the DinD creates the
  socket again.
- The user who runs the tools cannot read or write the socket.

When the socket is missing or is not a socket, the error asks you to
start the DinD, or to restart it when it runs.

## Settings

The feature accepts settings only in the global scope.

| Setting | Use |
|---|---|
| `root` | Required. The parent of the per-workspace DinD directories. A workspace with `dind` does not start without it. |

The cleanup of what a failed run left reads `root` from `trust.yaml`
again. So when you change `root` after a failed run, the cleanup of what
the run left uses the new value. When you remove `root`, the cleanup of
what the run left fails, and `status` keeps reporting what remains.
