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

A program in the box sends a request for an upstream to the address that
`access` selects, with `Authorization: Bearer <token>`. `<token>` is a
token for the credential proxy. `config.yaml` can set a token as the value
of a variable of the box, and can select a token that only 1 upstream
accepts. See ["config.yaml"](workspace.md#configyaml). The proxy checks
the token, adds the secret to the request in the way that `type`
selects, and relays the request to `url`. So the box gets the token for
the proxy, and not the secret. The box sends the token in the header
`Authorization`. The proxy removes this header before it relays the
request, or replaces its value with the secret when the secret goes into
this header. An upstream with the type `cncf-distribution` takes the token
for the proxy in another form. See
["Upstreams with the type `cncf-distribution`"](#upstreams-with-the-type-cncf-distribution).

An upstream has the following keys:

| Key | Use |
|---|---|
| `type` | Required. The way in which the proxy adds the secret. See the table below. |
| `url` | Required. The URL of the service, in the form `https://<host>` or `https://<host>:<port>`, with a lowercase host name and no path. |
| `secret` | Required. A file with the secret on 1 line, which only the current user can read. |
| `header` | Required with the type `custom`, and not allowed with another type. The name of the header that gets the secret. The name must have only letters, digits and `-`, and must start with a letter. It must not be any of `Connection`, `Content-Length`, `Host`, `Keep-Alive`, `Proxy-Connection`, `TE`, `Trailer`, `Transfer-Encoding` and `Upgrade`, because HTTP defines these headers to control the connection, the target or the framing of the request. |
| `read_only` | Optional. With `true`, the proxy relays only the methods `GET` and `HEAD`, and answers each other method with the status 405. The default is `false`, which relays each method. |
| `access` | Optional. The address to which the box sends a request for the upstream. With `name`, the address is `http://<name>/`, where `<name>` is the name of the upstream. With `intercept`, the address is `url`. See ["Upstreams with `access: intercept`"](#upstreams-with-access-intercept). The default is `name`. |

| Type | What the proxy adds | Form of the secret |
|---|---|---|
| `bearer` | `Authorization: Bearer <secret>` | `b64token` of RFC 6750 |
| `custom` | `<header>: <secret>`, where `<header>` is the value of the key `header` | Only the visible characters of ASCII, without the space |
| `cncf-distribution` | `Authorization: Bearer <token>`, where `<token>` is a token that the proxy gets with the secret. See ["Upstreams with the type `cncf-distribution`"](#upstreams-with-the-type-cncf-distribution). | `<user>:<password>`, with only the visible characters of ASCII, without the space, and without `:` in `<user>` |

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

### Upstreams with `access: intercept`

An upstream with `access: intercept` lets a program in the box use the
URL of the service, such as `https://api.example.com`. The box resolves
the host of `url` to the address of the credential proxy, and the proxy
accepts the requests with TLS on the port of `url`. So the box cannot
reach another port of that host, such as the port 22 of git over SSH.

At each start of the box, the tools create a new CA with the command
`openssl` of the host. With the CA, they issue a certificate for each
host that an upstream of the run intercepts. Then they delete the private
key of the CA. The box gets the certificate of the CA in
`/run/normalbox/ca.crt`, and gets no private key.

A program in the box connects to an intercepted host only when it trusts
the certificate of the CA. The workspace must do the following:

- Add the certificate to the CA store of the box, or give it to each
  program that uses its own list of CAs.
- Add the certificate when the box starts, and not in the Dockerfile,
  because the certificate changes at each start.
- Restart the box within 365 days after its start, because the
  certificates expire then.

The certificate of the CA has name constraints, which permit only the
intercepted hosts and the names under these hosts, and permit no IP
address. So a client that checks the name constraints accepts no
certificate of the CA for another host.

The proxy resolves an intercepted host with the public DNS server
`8.8.8.8`, because the DNS server of Docker gives the address of the
proxy for that host. The following limits apply:

- The host must have a public DNS record.
- The proxy sends the name of the host to `8.8.8.8`, which Google runs.
- The proxy cannot reach the upstream when the network of the host
  blocks DNS to `8.8.8.8`.

2 or more upstreams with `access: intercept` can have the same host and
port, for example to use 2 secrets of 1 service, unless any of them has
the type `cncf-distribution`. See
["Upstreams with the type `cncf-distribution`"](#upstreams-with-the-type-cncf-distribution).
The proxy then selects the upstream by the token of the request. So each
of these upstreams accepts only its own token, which
`from: {proxy_token: <name>}` of `config.yaml` gives. None of them
accepts the token of `from: proxy_token`. A run stops when `config.yaml`
requests such an upstream and gives no token of it, because no request
could select the upstream. An upstream with `access: intercept` that is
alone on its host and port accepts both tokens.

An upstream with `access: intercept` must meet the following conditions:

- The port of `url` is not 80, where the proxy accepts the requests of
  the upstreams with `access: name` without TLS.
- The host of `url` is not the name of an upstream with `access: name`
  of the same run. An upstream with `access: name` of the same run does
  not have this host in its `url` either, because the proxy would
  resolve that host to its own address.
- The host of `url` is not the host name of the app, which is
  `<workspace>.localhost` (see [app-gateway.md](app-gateway.md)).

The following upstreams give 2 secrets of 1 service to a workspace, and
`config.yaml` gives a token of each upstream to a variable of the box:

```yaml
# trust.yaml
upstreams:
  example-development:
    type: bearer
    access: intercept
    url: https://api.example.com
    secret: ~/.config/normalbox/secrets/example-development
  example-test:
    type: bearer
    access: intercept
    url: https://api.example.com
    secret: ~/.config/normalbox/secrets/example-test
```

```yaml
# config.yaml
env:
  EXAMPLE_DEVELOPMENT_KEY:
    from: {proxy_token: example-development}
  EXAMPLE_TEST_KEY:
    from: {proxy_token: example-test}
upstreams: [example-development, example-test]
```

### Upstreams with the type `cncf-distribution`

An upstream with the type `cncf-distribution` is a registry of container
images that authenticates a request as the
[Token Authentication Specification](https://distribution.github.io/distribution/spec/auth/token/)
of CNCF Distribution defines. The proxy gets a token from the realm as the
client of the specification, with the secret as the credentials of
`Basic`, and relays the request with the token. So the box gets neither
the secret nor the token of the realm.

With `access: name`, a client in the box names the registry
`<name>:80` in the reference of an image, where `<name>` is the name of
the upstream, and sends the requests over HTTP without TLS. The reference
must have the port, because a client reads the first component of a
reference as a registry only when the component has `.` or `:`, or is
`localhost` (`splitDockerDomain` in `normalize.go` of
[distribution/reference](https://github.com/distribution/reference)).
The client must allow HTTP for the registry.

An upstream with the type `cncf-distribution` and `access: intercept`
must have a host or a port other than the host and the port of each
other upstream of the run.

The proxy resolves the host of the registry and the host of the realm
with the public DNS server `8.8.8.8`, for both values of `access`. The
reason is that another upstream of the run can intercept the host of the
realm. The limits of
["Upstreams with `access: intercept`"](#upstreams-with-access-intercept)
that come from `8.8.8.8` apply.

The proxy accepts the token of the proxy as the password of `Basic`, with
any user name. It answers a request without a token that the upstream
accepts with the status 401 and `WWW-Authenticate: Basic realm="normalbox"`.

As the client of the specification, the proxy does the following:

- It reads the challenge from the answer of the registry to `/v2/`, and
  keeps the realm and the service for 1 hour. When it cannot get a token,
  it reads the challenge again for the next request.
- It requires `https` for the realm.
- When the registry answers `/v2/` with the status 200, it relays each
  request without `Authorization`.
- It asks for the
  [scope](https://distribution.github.io/distribution/spec/auth/scope/) of
  the repository that the path of the request names. The action is `pull`
  for `GET` and `HEAD`, `delete` for `DELETE`, and `pull,push` for each
  other method. A mount of a blob (`?mount=<digest>&from=<name>`) also
  asks for `pull` of `<name>`.
- It keeps a token until 30 seconds before the token expires.

The proxy does not limit the repositories or the actions, and relays a
request with any other path to the registry. The secret decides what the
box can do in the registry.

The proxy answers with the status 502 when it cannot get a token, or when
the token is not a `b64token` of RFC 6750. It removes `WWW-Authenticate`
from an answer of the registry.

The proxy relays a body of any size, and does not keep the body in a
file.

`read_only` makes the proxy relay only `GET` and `HEAD`, so the box can
only pull.

The following upstream gives the Container Registry of GitLab to a
workspace:

```yaml
# trust.yaml
upstreams:
  gitlab-containers:
    type: cncf-distribution
    url: https://gitlab.example.com:5050
    secret: ~/.config/normalbox/secrets/gitlab-containers
```

```yaml
# config.yaml
env:
  GITLAB_CONTAINERS_TOKEN:
    from: {proxy_token: gitlab-containers}
upstreams: [gitlab-containers]
```

The file of the secret must hold `<user>:<token>` of GitLab. A program in
the box can then push an image of the DinD with `skopeo`:

```sh
skopeo copy --src-daemon-host "$DOCKER_HOST" --dest-creds "normalbox:$GITLAB_CONTAINERS_TOKEN" \
    --dest-tls-verify=false \
    docker-daemon:example:latest docker://gitlab-containers:80/group/project/example:latest
```

With `access: intercept`, the reference is
`gitlab.example.com:5050/group/project/example:latest`, and the box needs
no option for HTTP. But the box must trust the certificate of the CA, and
cannot reach another port of `gitlab.example.com`.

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
