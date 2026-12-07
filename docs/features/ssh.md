# The feature ssh

The ssh-agent that the flavor chooses.

Only `trust.yaml` can enable this feature, because the agent gives the
container the use of keys of the host. This feature cannot be the `app`
of a flavor.

## Requirements on the host

The host must run each agent as a service. An agent must hold only the
keys that the programs in the box may use.

## What the container gets

- The socket of the agent at `/run/normalbox/ssh-agent.sock`.
- `SSH_AUTH_SOCK`, which is set to the path of the socket.
- The volume `~/.ssh`, so the programs in the box can write `known_hosts`
  and `config` there.

## Settings

The global scope accepts these settings:

| Setting | Use |
|---|---|
| `agents` | Required. The named sockets of the agents. |

The flavor scope accepts these settings:

| Setting | Use |
|---|---|
| `agent` | Required. The name of the agent in `agents` of the global scope that the container gets. A workspace with `ssh` does not start without it. |

Workspaces that need different agents need different flavors.
