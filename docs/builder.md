# The builder

The builder of a workspace builds the image of the workspace. It is a
rootless BuildKit in a container on the daemon of Docker. "Dockerfile" in
[workspace.md](workspace.md) states the limits of a build.

The following files of BuildKit v0.35.1 are the sources of this file.
They were read at the commit `412cc86ad3c4252b82e929f9b1b1ad167376ded8`
of https://github.com/moby/buildkit:

- `docs/rootless.md`, which this file calls the rootless document.
- `executor/oci/spec_linux.go` and `go.mod`, which were read and not
  run.

## The container

`start` does the following steps for a build:

1. It pulls the image `moby/buildkit:rootless` of Docker Hub. The tag
   moves with each release of BuildKit.
2. It removes the container of the builder, which a killed run can
   leave. With `--rebuild`, it also removes the volume of the state.
3. It starts the container.
4. It loads the egress limits into the network namespace of the
   container. See [egress.md](egress.md).
5. It runs the build through the `remote` driver of Docker Buildx.
   Buildx connects to BuildKit through the daemon of Docker, so the
   container publishes no port.
6. It removes the container.

The container has the following options:

- It is not privileged, and it has only the capabilities `SETUID` and
  `SETGID`. The programs `newuidmap` and `newgidmap` of the image need
  them to write the ID maps of the user namespace of BuildKit.
- It has the seccomp profile of "The seccomp profile".
- It has `apparmor=unconfined` and `systempaths=unconfined`, which
  remove the AppArmor profile and the masked paths that Docker gives a
  container by default. The rootless document requires both. It states
  that BuildKit needs the first one for its mounts and the second one
  for the `/proc` of each build step, and that the second one is safe
  when BuildKit does not run as root.

BuildKit runs in the container as the Unix user with the ID 1000. The
rootless document states the IDs of a build step. Root of a build step
is the ID 1000 of the container, and the IDs 1 to 65536 of a build step
are the IDs 100000 to 165535 of the container.

The rootless document states that the network mode of rootless BuildKit
is always `network.host`. So a build step runs in the network namespace
of the container, which has the egress limits.

## The seccomp profile

The profile is the default profile of Docker with the following 2
changes:

- It keeps only the native ABI of each architecture. The default profile
  does not allow a socket of vsock, but a program of a 32-bit ABI can
  create a socket with the system call `socketcall`, and the rules
  cannot check the family of that socket. Without the 32-bit ABIs, the
  profile is meant to stop each program of a 32-bit ABI. "What was
  checked" states that this was not checked.
  [dind-host.md](dind-host.md) describes what a container can reach over
  vsock on WSL.
- It allows the system calls `clone`, `keyctl`, `mount`, `pivot_root`,
  `sethostname`, `setns`, `umount2` and `unshare`. The default profile
  does not allow them to a container without the capability `SYS_ADMIN`,
  except `clone` without a flag of a namespace. Rootless BuildKit needs
  each of them.

A process keeps the seccomp filters of its parent (`seccomp(2)`). So the
profile also applies to each build step.

BuildKit also gives each build step a profile of its own.
`executor/oci/spec_linux.go` shows that this profile is the default
profile of the Go module `github.com/moby/profiles/seccomp`, and `go.mod`
names v0.3.0 of the module. `seccomp/seccomp_linux.go` of
https://github.com/moby/profiles at the commit
`4b8214fc4971e06172938a1f1554ccff6647ee80`, which is that version, adds
the 32-bit ABIs of the architecture to the profile. By this reading, the
profile of BuildKit alone does not stop the socket of vsock from
`socketcall`.

## Requirements

- A container of the daemon must have the IDs 100000 to 165535, because
  the image maps the IDs of a build step to them. The daemon of "What
  was checked" ran in a container of a rootless daemon, and its
  containers did not have these IDs.
- The kernel must let a Unix user without privileges create a user
  namespace. The rootless document lists the settings that some
  distributions need for this, such as
  `kernel.apparmor_restrict_unprivileged_userns=0` on Ubuntu 24.04. It
  was not checked whether the builder needs these settings.

## What was checked

The following was checked with Docker Engine 29.10.1, Docker Buildx
v0.39.1 and BuildKit v0.35.1 on Linux 6.18.58.1-microsoft-standard-WSL2.
The daemon ran in a container of a rootless daemon, as
[dind-host.md](dind-host.md) describes. The image of the check was the
image of BuildKit with other subordinate IDs, which fit that daemon.

- A build with a cache mount ran, and Docker got the image.
- BuildKit did not start with the default seccomp profile of Docker.
  With a profile that lacked any 1 of the 8 system calls, BuildKit did
  not start, or it did not run a build step.
- BuildKit did not start without the capabilities `SETUID` and
  `SETGID`.
- A build step could not open a packet socket, could not create a user
  namespace or a mount namespace, could not mount a file system, and
  could not set the host name.
- A build also ran without `systempaths=unconfined`.

The following was not checked:

- A daemon whose containers have the IDs 100000 to 165535, and the
  image with its own subordinate IDs.
- A host with AppArmor.
- Whether the profile stops a program of a 32-bit ABI and a socket of
  vsock. The rootless daemon of the check ran under a filter that denies
  both.
