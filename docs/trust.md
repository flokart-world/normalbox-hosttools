# trust.yaml

The host decides what a workspace gets in `~/.config/normalbox/trust.yaml`
(`$XDG_CONFIG_HOME/normalbox/trust.yaml`). No program in a box may write
this file. The tools read it only when the current user owns it and no
other user can write it.

```yaml
builder:                        # settings of the builder for the whole host
  apparmor: normalbox-builder
configurations:                 # settings of the features for the whole host
  claude:
    config_dir: /home/me/normalbox-claude
  dind:
    root: /run/dockerbot        # parent of the per-workspace DinD directories
    command: [sudo, -n, -u, dockerbot, /usr/local/libexec/dockerbot-dind]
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
    shm_size: 256m              # size of /dev/shm of the box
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
  # The sign-in pages that Claude Code 2.1.337 opens
  claude-code: [https://claude.com, https://platform.claude.com]
workspaces:
  my-project:
    path: /home/me/src/my-project
    upstreams: [gitlab]
    callback_sites: [claude-code]
```

| Key | Use |
|---|---|
| `builder` | Optional. `apparmor` is the name of the AppArmor profile of the host under which the container of the builder runs. Without it, the container runs under no AppArmor profile. See ["The AppArmor profile"](builder.md#the-apparmor-profile). |
| `configurations` | Optional. The settings of the features in the global scope, which is the whole host, by the name of the feature. See ["Features"](#features) and ["Settings of the features"](#settings-of-the-features). |
| `flavors` | Named flavors. A flavor is a set of an app, features and their settings. See ["Flavors"](#flavors). |
| `upstreams` | Optional. Named services that the credential proxy relays to. See ["Upstreams"](#upstreams). |
| `callback_sites` | Optional. Named lists of the origins of the pages that may send the browser to a callback in the container, such as a sign-in page. An origin must be `https://<host>` or `https://<host>:<port>` in lowercase, without the port 443. See ["Callbacks of sign-ins"](link-hook.md#callbacks-of-sign-ins). |
| `workspaces` | The registered workspaces. `path` is the directory of the workspace. `upstreams` and `callback_sites` list the names of the entries above that the workspace may use. `flavor` is the name of the flavor of the workspace. A workspace without `flavor` uses the flavor `default`, and `flavors` must then define it. |

The names of the entries of `flavors`, `upstreams`, `callback_sites` and
`workspaces`, and the names of the agents of the feature `ssh`, must be
lowercase RFC 1123 labels. Such a label has 1 to 63 lowercase letters,
digits and `-`, with no `-` at the start or the end, so such a name cannot
have `_`. The name of an upstream needs this form, because the box uses it
as a host name. The tools check the other names in this list with the same
rule. A path must be absolute, and `~` is expanded.

The `path` of a workspace must meet the following conditions:

- It is the real path of the directory.
- The directory is not inside the directory of another workspace.
- The directory overlaps none of the following paths, because a program
  in the box can write each file of the directory. A directory overlaps a
  path when the directory is the path, holds the path or is inside the
  path.
  - The secret of an upstream.
  - The tools.
  - `trust.yaml`.
  - A directory where the tools keep their files, such as the directory
    of `trust.yaml`.
  - A path of a setting of a feature that no workspace may overlap. The
    document of each feature states these settings.

  The tools compare the directory with the real path of each of these
  paths. So the target of a symbolic link must not overlap the directory
  either. The tools also refuse a path whose resolution reads an entry of
  the directory, because a program in the box can replace such an entry
  with a symbolic link.
- The directory meets the conditions of
  ["Paths that the box can write"](#paths-that-the-box-can-write).

A subcommand accepts `<dir>` only when the real path of `<dir>` is the
`path` of a workspace. The workspace takes its name from this
registration.

## Paths that the box can write

The box mounts `path` of the workspace, and a program in the box can
write it. A feature can add more paths of the host that the box mounts
and can write. The document of each feature states these paths.

A program in the box can be root in the box, and the Docker Engine of
the host is rootful. So root in the box is root for the files of these
paths, and the program can create the following files in them:

- A file of root with the set-user-ID bit, or a file with capabilities.
  A user of the host who runs the file gets the privileges of root.
- A device file, such as the device of a disk. A user of the host who
  opens the file reads and writes the device.

The Unix user who runs the tools can already become root, because the
user can use the rootful daemon of Docker. But the files give root to
each other user of the host who reaches them. `dockerbot` of
[dind-host.md](dind-host.md) is such a user, and a program that escapes
a DinD runs as `dockerbot`.

Therefore each of these paths must meet either of the following
conditions:

- Its file system is mounted with the options `nosuid` and `nodev`.
  With these options, the kernel ignores the set-user-ID bit and the
  capabilities of a file, and does not open a device file (`mount(8)`).
- A directory above the path belongs to the user who runs the tools or
  to root, and gives no access to the group and to the others, such as a
  directory with the mode `0700`. The mode of the path does not count,
  because root in the box can change it.

Before the box starts, the tools check each of these paths. The tools
do not start a workspace with a path that meets neither condition. The check has the
following limits:

- The tools check the paths only when the box starts. A later change of
  a mount or of a mode on the host is not detected.
- The tools check a path before the container starts, and Docker
  resolves the path again when the container starts. A user of the host
  who can write a directory above the path can replace the path between
  the check and the start, for example with a symbolic link, and the box
  then mounts the replacement. The document of a feature states when a
  mount of the feature does not have this limit.
- The tools do not check the volumes of Docker, which are in the data
  root of the daemon.
- The tools do not detect a second place where the same file system is
  mounted.

## Upstreams

A program in the box sends a request for an upstream to `http://<name>/`,
where `<name>` is the name of the upstream, with
`Authorization: Bearer <token>`. `<token>` is a token for the
credential proxy. `config.yaml` can set a token as the value of a
variable of the box, and can select a token that only 1 upstream
accepts. See ["config.yaml"](workspace.md#configyaml). The proxy checks
the token, adds the secret to the request in the way that `type`
selects, and relays the request to `url`. So the box gets the token for
the proxy, and not the secret. The box sends the token in the header
`Authorization`. The proxy removes this header before it relays the
request, or replaces its value with the secret when the secret goes into
this header.

An upstream has the following keys:

| Key | Use |
|---|---|
| `type` | Required. The way in which the proxy adds the secret. See the table below. |
| `url` | Required. The URL of the service, in the form `https://<host>` or `https://<host>:<port>`, with a lowercase host name and no path. |
| `secret` | Required. A file with the secret on 1 line, which only the current user can read. |
| `header` | Required with the type `custom`, and not allowed with another type. The name of the header that gets the secret. The name must have only letters, digits and `-`, and must start with a letter. It must not be any of `Connection`, `Content-Length`, `Host`, `Keep-Alive`, `Proxy-Connection`, `TE`, `Trailer`, `Transfer-Encoding` and `Upgrade`, because HTTP defines these headers to control the connection, the target or the framing of the request. |
| `read_only` | Optional. With `true`, the proxy relays only the methods `GET` and `HEAD`, and answers each other method with the status 405. The default is `false`, which relays each method. |

| Type | What the proxy adds | Form of the secret |
|---|---|---|
| `bearer` | `Authorization: Bearer <secret>` | `b64token` of RFC 6750 |
| `custom` | `<header>: <secret>`, where `<header>` is the value of the key `header` | Only the visible characters of ASCII, without the space |

`read_only` restricts only the methods. RFC 9110 defines `GET` as a safe
method, which does not request a change of data. But an upstream can
change data in response to `GET`. In that case, `read_only` does not prevent the box from changing the data. So use a
secret that can only read, when the service offers such a secret. An API
that reads data in response to `POST`, such as a search, cannot be used
with `read_only`.

The following upstream adds the secret in the header `X-API-Key`, and
relays only the methods `GET` and `HEAD`:

```yaml
upstreams:
  example:
    type: custom
    header: X-API-Key
    read_only: true
    url: https://api.example.com
    secret: ~/.config/normalbox/secrets/example
```

## Features

A feature is a unit of what normalbox adds to a workspace. The tools have
the following features. The document of each feature states which files
can enable the feature, whether the feature can be the app of a flavor,
what the container gets, and the settings of the feature.

| Feature | Effect |
|---|---|
| [`vscode`](features/vscode.md) | VS Code as `code serve-web`. |
| [`claude`](features/claude.md) | Claude Code. |
| [`dind`](features/dind.md) | The Docker daemon of the workspace, which runs only while the workspace runs. |
| [`ssh`](features/ssh.md) | The ssh-agent that the flavor chooses. |
| [`git`](features/git.md) | The system configuration of git. |
| [`gpu`](features/gpu.md) | The devices of CDI that the host gives, such as the GPUs of NVIDIA. |

A workspace does not share its volumes with another workspace.

## Flavors

A flavor has the following keys:

| Key | Use |
|---|---|
| `app` | Required. The feature whose program the window that `open` opens shows. The feature must be one that can be the app. |
| `features` | Optional. The features that the flavor enables. |
| `configurations` | Optional. The settings of the features in the flavor scope, by the name of the feature. See ["Settings of the features"](#settings-of-the-features). |
| `shm_size` | Optional. The size of the tmpfs on `/dev/shm` of the box, as a positive integer with the unit `m` (MiB) or `g` (GiB), such as `256m`. Without it, the box gets the default size of the Docker daemon. |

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

## Settings of the features

`configurations` at the top level of `trust.yaml` holds the settings in
the global scope, which is the whole host. `configurations` of a flavor
holds the settings in the flavor scope. Each feature defines the scopes
in which it accepts settings, and how it uses the settings of the 2
scopes. Both scopes follow these rules:

- An entry with a name that is not a feature of the tools is ignored.
- An entry of a feature that no workspace enables is checked, but has no
  effect. So you can remove a feature from `features` and keep its
  settings.
- A key in an entry that the feature does not define in the scope is an
  error.

The document of each feature lists the settings that the feature accepts
in each scope.
