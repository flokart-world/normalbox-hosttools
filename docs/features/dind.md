# The feature dind

The Docker daemon that the host runs for the workspace, which is called
the dind of the workspace.

`trust.yaml` and `config.yaml` can enable this feature. The host decides
whether the dind of a workspace runs, so `config.yaml` cannot give a
workspace a dind that the host does not run. This feature cannot be
the `app` of a flavor.

## Requirements on the host

The host runs a Docker daemon for each workspace. The daemon creates
`<root>/<name>/docker.sock`, where `<root>` is the setting `root` and
`<name>` is the name of the workspace.

The daemon must run with `live-restore` disabled, so that the containers
on the daemon stop when the daemon stops. When a cleanup of the workspace
cannot reach the socket, the cleanup fails, and its error asks you to
start or restart the daemon. The box mounts the directory of the socket
with write access, so an attacker can remove the socket when the Unix
user of the container can write the directory. A missing socket
therefore does not show that the dind has stopped.

## What the container gets

- `<root>/<name>` at `/run/dind`.
- `DOCKER_HOST`, which names the socket in `/run/dind`.

A workspace does not start when `<root>/<name>` does not exist.

Each cleanup of the workspace stops the containers that remain on the
dind, after `stop.sh`.

## Settings

The feature accepts settings only in the global scope.

| Setting | Use |
|---|---|
| `root` | Required. The parent of the per-workspace dind directories. A workspace with `dind` does not start without it. |

The cleanup of what a failed run left reads `root` from `trust.yaml`
again. So when you change `root` after a failed run, the cleanup of what
the run left uses the new value. When you remove `root`, the cleanup of
what the run left fails, and `status` keeps reporting what remains.
