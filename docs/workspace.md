# Files of a workspace

The workspace keeps these files in `.normalbox/`. The tools copy
`.normalbox/` without following symbolic links, and build the image from
the copy. An entry that is a symbolic link, or that is neither a regular
file nor a directory, stops the run. The copy has limits on its size, its
number of entries and its depth, and the error names the limit that the
run exceeds. `config.yaml` must not be a symbolic link either.

| File | Use |
|---|---|
| `Dockerfile` | The image of the workspace. See ["Dockerfile"](#dockerfile). |
| `config.yaml` | The settings that the workspace requests. See ["config.yaml"](#configyaml). |
| `start.sh` | Optional. Runs in the container after the app starts. |
| `stop.sh` | Optional. Runs in the container during the cleanup. See ["stop.sh"](#stopsh). |

## Dockerfile

The copy of `.normalbox/` is the build context. The image must contain
`bash` 5.1 or later, `curl`, `sha256sum`, `tar`, `id` and `install`, and
the Unix user of the container that `config.yaml` names. That Unix user
must have the uid of the Unix user of the host. The build gets that uid
as a build arg. See ["Build args"](#build-args).

The image must have no label other than the labels that the OCI Image
Specification defines, such as `org.opencontainers.image.version`
(["Pre-Defined Annotation Keys"](https://github.com/opencontainers/image-spec/blob/v1.1.1/annotations.md#pre-defined-annotation-keys)
of v1.1.1). `start` fails for an image with another label, and names the
label. An image gets the labels of the image that its last stage builds
on, and the stable syntax of a Dockerfile has no instruction that removes
a label ("LABEL" in the Dockerfile reference of BuildKit v0.35.1). So
build on an image without such a label. A container gets the labels of
its image, and a program of the host can act on the labels of each
container, for example a reverse proxy that reads its routes from them.
A program in the box can write the Dockerfile, so the labels would let
that program control such a program of the host.

A program in the box can write the Dockerfile. So the build runs on a
builder of the workspace, and it does not use the configuration of your
Docker client. The builder is a rootless BuildKit in a container on the
daemon of your current Docker context. Docker Buildx runs in the same
container, and not on the host. The container exists only during
the build. [builder.md](builder.md) describes the builder. The build has
the following limits:

- It cannot use an image that only the daemon has, such as an image that
  you built with `docker build`. The build pulls each image from a
  registry.
- It cannot pull an image that needs the credentials of a registry, such
  as the credentials that `docker login` stores or that an environment
  variable holds. ["Buildx"](builder.md#buildx) states the reason.
- It cannot connect to a service on the loopback interface of the host.
- It cannot send a packet to an address that is not public, except to
  port 53 of the name servers of the host. See
  ["The rules of the builder"](egress.md#the-rules-of-the-builder).
  These 2 limits also hold for the requests that Buildx makes for a
  registry of the Dockerfile.
- It does not get the proxy settings of `config.json` as build args.
- It cannot use a user or a group with an ID above 65536.
- It cannot run a step with `RUN --security=insecure`.
- It cannot run a program of an ABI other than the native ABI of the
  architecture, such as a 32-bit program.
  ["The seccomp profile"](builder.md#the-seccomp-profile) states the
  reason.

The builder keeps the cache of the builds of the workspace in a volume
that only this builder uses. The cache holds the layers and the cache
mounts of `RUN --mount=type=cache`. `start --rebuild` discards the volume
before the build.

### Build args

The build gives the Dockerfile the following build args:

- `HOST_UID` and `HOST_GID`, the uid and the gid of the Unix user of the
  host.
- `NORMALBOX_WORKSPACE_DIR`, the path at which the container mounts the
  workspace. The path is `/workspaces/<name>`, and `<name>` is the name
  of the workspace in `trust.yaml`.

The names that start with `NORMALBOX_` are reserved for normalbox. The
Dockerfile must not declare a build arg with such a name for another
use, because a later release can give a build arg with that name, and
the build arg then replaces the default value of the declaration.

A build arg exists only during the build, and only in a stage that
declares it with `ARG`. A use of a build arg that the stage does not
declare results in an empty string. The check `UndefinedVar` reports
such a use, but a failed check is only a warning by default, so the
build continues ("ARG" and "check" in the Dockerfile reference of
BuildKit v0.35.1). So declare the build arg in each stage that uses
it, as in the following example:

```dockerfile
ARG NORMALBOX_WORKSPACE_DIR
ENV PATH=${PATH}:${NORMALBOX_WORKSPACE_DIR}/bin
```

The container also gets the environment variable
`NORMALBOX_WORKSPACE_DIR` with the same path, so `start.sh`, `stop.sh`
and a program in the container can read it without `ENV`. `config.yaml`
must not set it in `env`.

## config.yaml

`config.yaml` accepts only these keys:

```yaml
user: vscode            # the Unix user of the container
env:                    # variables of the container, as quoted strings
  DATABASE_URL: "postgres://localhost:5432/db"
  NGINX_TOKEN:          # a token of the credential proxy for each upstream
    from: proxy_token
  GITLAB_TOKEN:         # a token of the credential proxy only for gitlab
    from: {proxy_token: gitlab}
features: [dind]        # features that the workspace requests
upstreams: [gitlab]     # upstreams of the credential proxy
```

`config.yaml` must not have an alias of YAML, such as `*name`.

A variable with `from: proxy_token` gets a token that each upstream of
the run accepts. A variable with `from: {proxy_token: <name>}` gets a
token that only the upstream `<name>` accepts, and `upstreams` must list
that upstream. The variables that name the same upstream get the same
token. The tools issue new tokens at each start of the box.

A request in `config.yaml` grants nothing. A run stops when the workspace
requests an upstream that `trust.yaml` does not grant to it. `features`
may name only the features whose documents state that `config.yaml` can
enable or request them, because a program in the box can write
`config.yaml`. A run stops when `features` names another feature, even
when `trust.yaml` enables it for the workspace. A run also stops when
`features` names a feature that `config.yaml` can only request, and
`trust.yaml` does not enable that feature for the workspace.
`config.yaml` holds no settings of the features. A feature in `features`
gets its settings from `trust.yaml`, in the scopes that the feature
accepts.

## stop.sh

`stop.sh` runs only when the container still runs. It runs before the
tools stop what the features leave and before the DinD stops. So it can
stop the services that the workspace started, such as the services on
the DinD.

The output of `stop.sh` goes to the log of the container, as the output
of `start.sh` does. normalbox does not show it. When the script fails or
does not end in time, normalbox saves the log of the container to
`box.log` in the state directory of the workspace, because the cleanup
removes the container and its log.
