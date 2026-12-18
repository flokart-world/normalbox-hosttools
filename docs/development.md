# Tests and checks

```
env NORMALBOX_WINDOWS_TEST=<mode> scripts/check.sh
```

`scripts/check.sh` runs ruff, shellcheck and the tests.

The tests of the filter of the ssh-agent run `ssh-agent`, `ssh-add` and
`ssh-keygen` of OpenSSH, and fail without them.

The tests that build images or run containers need
`NORMALBOX_DOCKER_TESTS=1` and a Docker daemon. Without the variable, they
are skipped.

The tests of the volume of the feature `dind` replace the path of the
directory of a DinD, and read what a container of the daemon then
mounts. The Docker daemon must run in the PID namespace and in the
mount namespace of the tests. On another daemon, the tests fail. Set
`NORMALBOX_DOCKER_SHARED_NAMESPACE_TESTS=skip` to skip them on such a
daemon.

The tests of the files of `dind_host/` run a privileged container with
systemd, in which they install these files. The tests of
`dockerbot-dind` run a program that replaces Docker and
`dockerd-rootless.sh`.
[dind-host.md](dind-host.md) describes these files.

The tests of `dockerd-seccomp` that create a socket of vsock need a
Docker daemon whose containers can create such a socket. The containers
cannot when the kernel has no vsock, or when the daemon already runs
under `dockerd-seccomp`. On such a daemon, the tests fail. Set
`NORMALBOX_DOCKER_VSOCK_TESTS=skip` to skip them on such a daemon.

The test of `dockerd-seccomp` that calls the system calls of the kernel
keyrings needs a Docker daemon whose containers can call them. The
containers cannot when the daemon already runs under `dockerd-seccomp`.
On such a daemon, the test fails. Set
`NORMALBOX_DOCKER_KEYRING_TESTS=skip` to skip it on such a daemon.

The tests of the builder pull the images `docker/buildx-bin:latest` and
`moby/buildkit:rootless`. They run the second image, which
needs the IDs that ["Requirements"](builder.md#requirements) states. On
a daemon without them, `NORMALBOX_TEST_BUILDKIT_IMAGE` must be set to an
image of rootless BuildKit whose `/etc/subuid` and `/etc/subgid` name IDs
that a container of the daemon has. The ranges must give a build step
the ID 65534, which `busybox` uses. For example, the following image fits
a daemon whose containers have the IDs 0 to 65536:

```dockerfile
FROM moby/buildkit:rootless
USER root
RUN printf 'user:1:999\nuser:1001:64536\n' | tee /etc/subuid > /etc/subgid
USER 1000:1000
```

`.github/workflows/ci.yml` runs these checks on GitHub Actions.

The tests of the scopes of the systemd user manager need
`NORMALBOX_SYSTEMD_TESTS=1`, the user manager and the session bus. Each
test uses a scope with a unique name. `tests/systemd/run.sh` runs
these tests in a container that runs systemd. Then it checks that the end
of the last session of a user sends SIGTERM to a process in such a scope.
The script needs a Docker daemon that can run a privileged container.

```
env NORMALBOX_SYSTEMD_TESTS=1 python3 -m unittest tests.test_user_scopes tests.test_link_hook
tests/systemd/run.sh
```

`NORMALBOX_WINDOWS_TEST` selects the mode of the tests of the bridge in
`normalbox/chrome_bridge/`. The tests fail when the variable is not set or
when a tool of the mode is missing. The tests do the same steps in the
modes `native` and `compat`. The mode selects the commands of the steps,
the directory where they run, and whether the test of the handle list
runs. The mode `skip` skips the tests of the bridge, and needs none of the
tools in the table.

| Mode | Compiler of C# 5 | Runner of programs | PowerShell |
|---|---|---|---|
| `native` (WSL) | `csc.exe` of .NET Framework 4 | Windows | `powershell.exe` |
| `compat` | `mcs` | `wine` with Wine Mono | `pwsh` |

Wine 10.0 ignored the handle list, so `compat` skips the test of the list.

```
env NORMALBOX_WINDOWS_TEST=native python3 -m unittest tests.test_chrome_bridge_on_windows
```

## A new release of BuildKit

["The seccomp profile"](builder.md#the-seccomp-profile) states why
`start` can fail at the build with a later release of BuildKit. The
tests of the builder run the same image when
`NORMALBOX_TEST_BUILDKIT_IMAGE` is not set, so they fail with such a
release. Do the following steps then:

1. Find which system call failed from the error of the failed build.
   The message of the error `EPERM` is "Operation not permitted"
   (`errno(3)`). The error can name the operation that failed and not
   the system call. In that case, find the system call that the program
   makes for the operation in the source of the program.
2. Find the rules of the system call in
   `normalbox/seccomp/docker-default.json`. The profile of the builder
   applies to BuildKit and to each build step, so the change also
   allows the system call to a build step, unless the profile of a
   build step denies it.
3. Add the system call to `_BUILDER_SYSCALLS` in
   `normalbox/seccomp/__init__.py`.
4. Add the system call to the list of
   ["The seccomp profile"](builder.md#the-seccomp-profile), and state
   there how the default profile of Docker limits it.
5. Run the tests of the builder.
