# The feature ssh

The ssh-agent that the flavor chooses.

Only `trust.yaml` can enable this feature, because the agent gives the
container the use of keys of the host. This feature cannot be the `app`
of a flavor.

## Requirements on the host

The host must run each agent as a service. An agent must hold only the
keys that the programs in the box may use.

## What the container gets

- The socket of [the filter](#the-filter) of the agent at
  `/run/normalbox/ssh-agent.sock`.
- `SSH_AUTH_SOCK`, which is set to the path of the socket.
- The volume `~/.ssh`, so the programs in the box can write `known_hosts`
  and `config` there.

## Settings

The global scope accepts these settings:

| Setting | Use |
|---|---|
| `agents` | Required. The named sockets of the agents. Each socket must be outside the directory of each workspace. |

The flavor scope accepts these settings:

| Setting | Use |
|---|---|
| `agent` | Required. The name of the agent in `agents` of the global scope that the container gets. A workspace with `ssh` does not start without it. |

Workspaces that need different agents need different flavors.

## The filter

The box does not get the socket of the agent, because a client of the
agent can do the following:

- Make the agent load a library of the host as a PKCS#11 or FIDO
  provider. ssh-agent of OpenSSH loads a library that matches its list
  of allowed providers. The default list of OpenSSH 10.0p2 is
  `/usr/lib*/*,/usr/local/lib*/*` (`DEFAULT_ALLOWED_PROVIDERS` in
  `ssh-agent.c`).
- Remove the keys.
- Lock the agent with a passphrase that the user does not know.

The supervisor listens on a socket in the runtime directory of the
workspace, and the box gets that socket. For each connection to that
socket, the filter opens a connection to the socket of the agent. So
the box can still use the agent after the host restarts it on the same
path.

The filter passes the following requests to the agent, and gives the
answer of the agent to the client. Section 8 of RFC 9987 defines the
types.

| Type | Request | Use |
|---|---|---|
| 11 | `SSH_AGENTC_REQUEST_IDENTITIES` | Lists the keys. |
| 13 | `SSH_AGENTC_SIGN_REQUEST` | Signs with a key. |

The filter answers each request of another type with
`SSH_AGENT_FAILURE`, and the agent does not receive the request. For
example, `ssh-add -l` in the box lists the keys, and `ssh-add` with the
file of a key fails.

The filter has the following limits:

- The box cannot use a key that `ssh-add -h` limits to destinations.
  `ssh` sends the extension `session-bind@openssh.com` before it asks
  for the keys, and continues when the extension fails. ssh-agent does
  not sign with such a key on a connection without the extension
  (OpenSSH 10.0p2).
- A message can have up to 262144 bytes, which is the limit of ssh-agent
  of OpenSSH 10.0p2. The filter ends a connection in which a client
  or the agent sends a longer message.
- The filter has up to 32 connections at the same time. It ends each
  connection over this number. The limit is only for the socket of the
  filter, so the programs that connect to the socket of the agent still
  reach the agent when a program in the box holds 32 connections.

The supervisor warns in the following cases, once for each of them.
["Warnings"](../commands.md#warnings) describes where the warnings go.

- The filter refuses a request. The warning names the type of the
  request, and the supervisor warns once for each type. It does not
  warn of an extension, because `ssh` sends one in normal use.
- The filter ends a connection over the limit of 32.
- The filter ends a connection that sends a message without a type or a
  message longer than the limit.
- The filter cannot accept a connection.
- The filter cannot connect to the socket of the agent.
- The agent fails or ends a connection before it answers a request.
- The filter fails on a connection with an error that it does not
  expect, such as a defect of the filter.
