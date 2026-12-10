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
  cannot check the family of that socket. With the profile, the kernel
  ends a program that makes a system call of another ABI, for the
  following reasons:
  - libseccomp takes the action `SCMP_ACT_KILL` for a system call of an
    architecture that the filter does not have, unless the program that
    creates the filter sets another action (`seccomp_attr_set(3)`).
    runc v1.5.3 sets no other action
    (`libcontainer/seccomp/seccomp_linux.go`). The ABI i386 of x86-64
    and the 32-bit ABI of arm64 are architectures of their own.
  - The ABI x32 has the architecture of x86-64. libseccomp 2.6.0 takes
    the same action for a system call of x32 when the filter does not
    have x32 (`_gen_bpf_arch` in `src/gen_bpf.c`). The documentation of
    libseccomp does not state this, so normalbox does not guarantee it
    with a later release of libseccomp.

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
  the image maps the IDs of a build step to them.
- The kernel must let a Unix user without privileges create a user
  namespace. The rootless document lists the settings that some
  distributions need for this, such as
  `kernel.apparmor_restrict_unprivileged_userns=0` on Ubuntu 24.04 or
  later.
