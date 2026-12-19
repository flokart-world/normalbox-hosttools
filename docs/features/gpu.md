# The feature gpu

The devices of CDI (Container Device Interface) that the host gives, such
as the GPUs of NVIDIA.

Only `trust.yaml` can enable this feature, because a device gives a
program in the box a path to a driver in the kernel of the host.
`config.yaml` can request this feature. A run stops when `config.yaml`
requests this feature and `trust.yaml` does not enable it for the
workspace. This feature cannot be the `app` of a flavor.

## Requirements on the host

- The Docker daemon that runs the container of the workspace must
  resolve the devices of CDI. Docker Engine 28.2 and later resolve them
  by default, because https://github.com/moby/moby/pull/49963 of the
  milestone 28.2.0 enabled CDI by default. Docker Engine 25.0 to 28.1
  resolve them only with the setting `"features": {"cdi": true}` of the
  daemon (`cli.Config.Features["cdi"]` in `cmd/dockerd/daemon.go` of
  Docker Engine 25.0.0 and 28.1.0).
  `docker info` lists the directories of the specifications as
  `CDI spec directories`.
- The host must have a specification of CDI for each device of the
  setting `devices`. The tools of the vendor generate the specification.
  For the GPUs of NVIDIA, NVIDIA Container Toolkit generates it:

  ```sh
  sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
  nvidia-ctk cdi list
  ```

  `nvidia-ctk cdi list` prints the names of the devices, such as
  `nvidia.com/gpu=all`. Generate the specification again after an update
  of the driver.

The host tools do not check the devices before the start. When the daemon
cannot resolve a device, the start of the container fails with the error
of the daemon, such as `unresolvable CDI devices nvidia.com/gpu=all`.

The box still runs with the runtime `runc`. The runtime of NVIDIA
Container Toolkit is not needed, because the daemon applies the
specification. ["The privileges of the containers"](../design.md#the-privileges-of-the-containers)
states why the box runs only with `runc`.

## What the container gets

What the specification of each device gives. A specification can give
the following:

- Device nodes, such as `/dev/nvidia0` or, on WSL, `/dev/dxg`.
- Bind mounts of files of the host, such as the libraries of the driver
  and `nvidia-smi`.
- Environment variables.
- Hooks, which run on the host when the container is created. A hook of
  NVIDIA Container Toolkit, for example, updates the cache of the dynamic
  linker in the container.

The programs of the image must be able to load the libraries that the
specification mounts.

## Settings

The global scope and the flavor scope accept the same setting:

| Setting | Use |
|---|---|
| `devices` | Optional. The fully qualified names of the devices of CDI, in the form `vendor/class=name`, such as `nvidia.com/gpu=all`. The list must have 1 or more names. |

The `devices` of the flavor replace the `devices` of the global scope.
The tools do not merge the 2 lists. A workspace with `gpu` does not start
when neither scope sets `devices`.

The following `trust.yaml` gives all the GPUs to the flavor `default`, and
only the GPU 0 to the flavor `ml`:

```yaml
configurations:
  gpu:
    devices: [nvidia.com/gpu=all]
flavors:
  default:
    app: vscode
    features: [gpu]
  ml:
    app: vscode
    features: [gpu]
    configurations:
      gpu:
        devices: [nvidia.com/gpu=0]
```

A name must have the form that CDI defines
(`ParseQualifiedName` in `pkg/parser/parser.go` of
container-device-interface v1.1.2):

- The vendor and the class have only ASCII letters, digits, `_`, `-` and
  `.`. They start with a letter and end with a letter or a digit.
- The name has only ASCII letters, digits, `_`, `-`, `.` and `:`. It
  starts and ends with a letter or a digit.

The specification of CDI (`SPEC.md` of container-device-interface
v1.1.2) does not allow `:` in the name of a device, but the parser of CDI
accepts it. NVIDIA Container Toolkit gives a name with `:` to a device of
MIG (Multi-Instance GPU) by default, such as `nvidia.com/gpu=0:1`
(`pkg/nvcdi/namer.go` of NVIDIA Container Toolkit v1.20.3). So the tools
accept `:`.

Compose gives a device of another form to Docker as a path of the host
(`getDeployResources` in `pkg/compose/create.go` of Docker Compose
v5.8.1). So this form also prevents a path of the host, such as
`/dev/mem`, from becoming a device of the box.

## What the host trusts

The specification of CDI decides what the container gets, and the host
tools do not read it. So a specification can give the box a mount or a
device that no other feature gives, for example a directory of the host
that the box can write. The host tools do not apply the checks of
["Paths that the box can write"](../trust.md#paths-that-the-box-can-write)
to such a mount. Only the user who manages the host must be able to
write the directories of the specifications.

A hook of a specification runs on the host when the container is
created. The update of the cache of the dynamic linker of NVIDIA
Container Toolkit runs `ldconfig` of the host as root, with the root
directory of the container as its root, and `ldconfig` reads the files of
the image (`UpdateLDCache` in `internal/ldconfig/ldconfig.go` of NVIDIA
Container Toolkit v1.20.3). A program in the box chooses these files
through the Dockerfile.
["What normalbox does not protect"](../design.md#what-normalbox-does-not-protect)
lists this risk.

## On WSL

On WSL, NVIDIA Container Toolkit generates a specification that gives
`/dev/dxg` and mounts the libraries of `/usr/lib/wsl/lib` and of the
driver store of Windows (`pkg/nvcdi/device-wsl.go` and
`pkg/nvcdi/driver-wsl.go` of NVIDIA Container Toolkit v1.20.3). A program
in the box then uses the GPU of Windows through `/dev/dxg`, which is a
path from Linux to the kernel of Windows. Without this feature, the box
does not get `/dev/dxg`, as
["What normalbox does not protect"](../design.md#what-normalbox-does-not-protect)
states.
