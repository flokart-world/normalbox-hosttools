# Files of a workspace

The workspace keeps these files in `.normalbox/`. The tools copy
`.normalbox/` without following symbolic links, and build the image from
the copy. An entry that is a symbolic link, or that is neither a regular
file nor a directory, stops the run. The copy has limits on its size, its
number of entries and its depth, and the error names the limit that the
run exceeds. `config.yaml` must not be a symbolic link either.

| File | Use |
|---|---|
| `Dockerfile` | The image of the workspace. See "Dockerfile". |
| `config.yaml` | The settings that the workspace requests. See "config.yaml". |
| `start.sh` | Optional. Runs in the container after the app starts. |
| `stop.sh` | Optional. Runs in the container during the cleanup. See "stop.sh". |

## Dockerfile

The copy of `.normalbox/` is the build context. The image must contain
`bash`, `curl`, `sha256sum`, `tar`, `id` and `install`, and the Unix user
of the container that `config.yaml` names. That Unix user must have the
uid of the Unix user of the host. The build gets the uid and the gid of
the Unix user of the host as the build args `HOST_UID` and `HOST_GID`.

The build does not use the configuration of your Docker client, because
an attacker in the box can write the Dockerfile. So the build has the
following limits:
- It cannot pull an image that needs the credentials of a registry, such
  as the credentials that `docker login` stores.
- It does not get the proxy settings of `config.json` as build args.

The build uses the daemon of your current Docker context.

## config.yaml

`config.yaml` accepts only these keys:

```yaml
user: vscode            # the Unix user of the container
env:                    # variables of the container, as quoted strings
  DATABASE_URL: "postgres://localhost:5432/db"
  GITLAB_TOKEN:         # the token of the credential proxy
    from: proxy_token
features: [dind]        # features that the workspace requests
upstreams: [gitlab]     # upstreams of the credential proxy
```

A request in `config.yaml` grants nothing. A run stops when the workspace
requests an upstream that `trust.yaml` does not grant to it. `features`
may name only the features whose documents state that `config.yaml` can
enable them, because an attacker in the box can write `config.yaml`. A run
stops when `features` names a feature that `config.yaml` cannot enable,
even when `trust.yaml` enables it for the workspace. `config.yaml` holds
no settings of the features. A feature in `features` gets its settings
from `trust.yaml`, in the scopes that the feature accepts.

## stop.sh

`stop.sh` runs only when the container still runs. It runs before the
tools stop what the features leave, such as the containers that remain on
the DinD. So it can stop the services that the workspace started, such as
the services on the DinD.
