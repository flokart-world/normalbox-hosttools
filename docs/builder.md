# The builder

The builder is a rootless BuildKit that builds the image of a workspace.
A workspace does not share its builder with another workspace. The
builder runs in a container on the daemon of Docker. Docker Buildx, the
client of BuildKit, runs in the same container.
["Dockerfile"](workspace.md#dockerfile) states the limits of a build.

The following files of BuildKit v0.35.1 are the sources of this file.
They were read at the commit `412cc86ad3c4252b82e929f9b1b1ad167376ded8`
of https://github.com/moby/buildkit:

- `docs/rootless.md`, which this file calls the rootless document.
- `executor/oci/spec_linux.go` and `go.mod`, which were read and not
  run.
- `exporter/oci/export.go` and
  `session/auth/authprovider/authprovider.go`.

## Requirements

- A container of the daemon must have the IDs 100000 to 165535, because
  the image maps the IDs of a build step to them.
- The kernel must let BuildKit in the container create a user
  namespace. On Ubuntu 24.04 or later, this needs one of the 2 ways of
  ["The AppArmor profile"](#the-apparmor-profile). The rootless document
  lists the settings that some other distributions need.

### The AppArmor profile

"Unprivileged user namespace restrictions" in the release notes of
Ubuntu 24.04 (https://discourse.ubuntu.com/t/39890) states that the
Ubuntu kernel restricts the use of a user namespace by each program
that is unprivileged and unconfined. BuildKit in the builder is such a
program, and the rootless document shows its error
`fork/exec /proc/self/exe: permission denied` for this restriction.

The release notes give the following 2 ways that apply to the builder:

- An AppArmor profile with the flag `unconfined` and the permission
  `userns,`. The release notes state that such a profile acts like the
  unconfined mode, in which AppArmor does not restrict the program, and
  that it adds the permission. Only the container of the builder gets
  the permission.
- `kernel.apparmor_restrict_unprivileged_userns=0`, which removes the
  restriction on the whole host. The release notes state that this
  setting does not mitigate the exploits of the kernel that use a user
  namespace. The rootless document names only this way.

For the profile, write the following text to
`/etc/apparmor.d/normalbox-builder`:

```
abi <abi/4.0>,
include <tunables/global>

profile normalbox-builder flags=(unconfined) {
  userns,
  include if exists <local/normalbox-builder>
}
```

Load the profile with
`sudo apparmor_parser -r -W /etc/apparmor.d/normalbox-builder`, as
"Load and unload profiles" in "AppArmor security profiles for Docker"
(https://docs.docker.com/engine/security/apparmor/) states. Then name
the profile in [`trust.yaml`](trust.md):

```yaml
builder:
  apparmor: normalbox-builder
```

The host must load the profile before `start`. A profile for the
builder must also allow the mounts of BuildKit, which are the reason
that the rootless document gives for `apparmor=unconfined`. The profile
above restricts nothing, so it allows them.

## The container

`start` does the following steps for a build:

1. It pulls the images `moby/buildkit:rootless` and
   `docker/buildx-bin:latest` of Docker Hub. The first tag moves with
   each release of BuildKit, and the second one with each release of
   Buildx.
2. It removes the 2 containers of step 3 and step 5, which a killed run
   can leave. With `--rebuild`, it also removes the volume that holds the
   layer cache and the cache mounts of the earlier builds.
3. It starts the container of the builder.
4. It loads [the egress limits](egress.md) into the network namespace
   of the container.
5. It copies the files of the build and the program of Buildx into the
   container. The program comes from a second container, which `start`
   creates from the image of Buildx and does not start.
6. It runs the build with Buildx in the container. Buildx connects to
   BuildKit through the socket of BuildKit in the container, so the
   container publishes no port. The build gives the digest of the
   manifest of the image.
7. It loads the image into Docker, unless Docker has an image of the
   workspace whose ID is that digest. For the load, Buildx writes the
   tarball of the image to its standard output, and `docker load` reads
   it. ["The load"](#the-load) states when the 2 values are equal.
8. It removes the 2 containers.

When a step fails and the container has exited, `start` shows the
output of the container before it removes the container.

The container has the following options:

- It is not privileged, and it has only the capabilities `SETUID` and
  `SETGID`. The programs `newuidmap` and `newgidmap` of the image need
  them to write the ID maps of the user namespace of BuildKit.
- It has the seccomp profile of
  ["The seccomp profile"](#the-seccomp-profile).
- It has `apparmor=unconfined` and `systempaths=unconfined`, which
  remove the AppArmor profile and the masked paths that Docker gives a
  container by default. The `docker run` command of the rootless
  document has both options, and the document gives the following
  reasons:
  - `apparmor=unconfined` allows BuildKit to mount filesystems.
    With the setting `builder.apparmor` of `trust.yaml`, the
    container has the named profile in place of `unconfined`, as
    ["The AppArmor profile"](#the-apparmor-profile) describes.
  - `systempaths=unconfined` allows each build step to have a `/proc`
    that only the build step uses. The document states that the option
    "potentially allows reading and writing dangerous kernel files from a
    container, but it is safe when you are running `buildkitd` as
    non-root".

BuildKit runs in the container as the Unix user with the ID 1000. The
rootless document states the following 2 facts about a build step:

- Root of a build step is the ID 1000 of the container, and the IDs 1 to
  65536 of a build step are the IDs 100000 to 165535 of the container.
- The network mode of rootless BuildKit is always `network.host`.

So a build step runs in the network namespace of the container, which
has the egress limits.

## Buildx

A program in the box can write the Dockerfile, so it chooses the
registries of a build. A registry can make the client of BuildKit request
a URL that the registry chooses, and can make the client send the
credentials that it finds for the registry (`FetchToken` and
`Credentials` in `session/auth/authprovider/authprovider.go`). So
normalbox runs Buildx in the container of the builder, where the
following facts hold:

- The requests of Buildx start in the network namespace of the
  container, which has the egress limits. The loopback interface that
  Buildx reaches is the loopback interface of the container.
- Buildx has no environment variable of the host.
- Of the files of the host, Buildx has only the bake file that normalbox
  writes and a copy of each build context.

## The load

`start` loads the image when the ID of the image in Docker differs from
the digest that the build gives. So the following 2 facts decide only
whether a `start` loads an image that Docker already has, and not which
image the container gets:

- A daemon with the containerd image store makes the ID of an image
  from the digest of the manifest or of the index that the image names
  (`daemon/containerd/image_list.go` of Docker Engine 29.10.1). The
  tarball that BuildKit writes for the load names the manifest of the
  image (`archiveexporter.WithManifest` in `exporter/oci/export.go`). On
  a daemon that makes the ID from another value, each `start` loads the
  image.
- BuildKit does not state that 2 builds give the same digest. In
  BuildKit v0.35.1, a build writes no time of its own into the image
  when no `SOURCE_DATE_EPOCH` is set. The Dockerfile frontend removes
  the creation time of the image config and gives each history entry
  the time of `SOURCE_DATE_EPOCH` or no time
  (`frontend/dockerfile/dockerfile2llb/convert.go`). The exporter then
  takes the missing times from the records of the layers
  (`exporter/containerimage/writer.go`). So a build whose steps all
  come from the cache gave the digest of the build before it. When the
  digests differ, `start` loads the image.

When the 2 values are equal, `start` does not load the image, and the
container gets the image that Docker has. Docker Engine 29.10.1 keeps
an image that it loaded but could not unpack (`LoadImage` in
`daemon/containerd/image_exporter.go`). It unpacks an image that is not
unpacked when it creates a container from the image (`getImageSnapshot`
in `daemon/containerd/image_snapshot.go`).

## The seccomp profile

The default profile of Docker does not allow some system calls that
rootless BuildKit needs. The `docker run` command of the rootless
document has the option `seccomp=unconfined`, and the document gives the
reason "For allowing several syscalls such as `unshare` (used by runc)
and `mount` (used by snapshotters, etc)". normalbox does not use that
option, because the option removes every protection of the default
profile of Docker. One of the protections that the builder keeps is
that a container cannot create a socket of vsock. The message of the
commit `c0757209089232c205605568c8c8ee325da001ce` of
https://github.com/moby/moby states its purpose: "Moby's default seccomp
profile denies direct AF_VSOCK socket creation so ordinary containers
cannot connect to virtual machines on the host."

BuildKit applies a profile to each build step. This file calls that
profile the profile of a build step. The profile of a build step is not
the profile of the builder. The profile of a build step does not deny a
socket of vsock that a program of a 32-bit ABI creates with the system
call `socketcall`, for the following reasons:

- `executor/oci/spec_linux.go` shows that the profile of a build step is
  the default profile of the Go module
  `github.com/moby/profiles/seccomp`, and `go.mod` names v0.3.0 of the
  module. The commit `4b8214fc4971e06172938a1f1554ccff6647ee80` of
  https://github.com/moby/profiles is v0.3.0.
  `seccomp/seccomp_linux.go` at that commit adds the 32-bit ABIs of the
  architecture to the profile of a build step.
- The rules of `seccomp/default.json` at that commit allow the system
  call `socket` only for the families that they list, and vsock is not
  one of these families. For an ABI that has `socketcall`, libseccomp
  2.6.0 also adds each of these rules for `socketcall`, and replaces the
  check of the family with a check that the call is `socket`
  (`abi_rule_add` in `src/syscalls.c`). So the rules allow
  `socketcall` to create a socket of any family.

Therefore normalbox builds a profile for the container, which this file
calls the profile of the builder. A process keeps the seccomp filters
of its parent (`seccomp(2)`), so the profile of the builder applies to
BuildKit and to each build step.

The default profile of Docker is `seccomp/default.json` of v0.3.0 of the
same module, as Docker Engine v29.10.1 vendors it. The profile of the
builder is the default profile of Docker with the following changes:

- It keeps only the native ABI of each architecture. With the profile of
  the builder, the kernel ends a program that makes a system call of
  another ABI, for the following reasons:
  - libseccomp takes the action `SCMP_ACT_KILL` for a system call of an
    architecture that the filter does not have, unless the program that
    creates the filter sets another action (`seccomp_attr_set(3)`).
    runc v1.5.3 sets no other action
    (`libcontainer/seccomp/seccomp_linux.go`). In libseccomp 2.6.0,
    the ABI i386 of x86-64 has the architecture `SCMP_ARCH_X86`, and the
    32-bit ABI of arm64 has the architecture `SCMP_ARCH_ARM`. The native
    ABIs have the architectures `SCMP_ARCH_X86_64` and
    `SCMP_ARCH_AARCH64` (`include/seccomp.h.in`).
  - libseccomp 2.6.0 has the architecture `SCMP_ARCH_X32` for the ABI
    x32. Its value differs from the value that the kernel uses, so that
    libseccomp can distinguish x32 from x86-64 (the comment at
    `SCMP_ARCH_X32` in `include/seccomp.h.in`). libseccomp 2.6.0 takes
    the same action for a system call of x32 when the filter does not
    have x32 (`_gen_bpf_arch` in `src/gen_bpf.c`). The documentation of
    libseccomp does not state this, so normalbox does not guarantee it
    with a later release of libseccomp.
- It allows the system calls `clone`, `mount`, `pivot_root`,
  `sethostname`, `setns`, `umount2` and `unshare` for rootless BuildKit.
  The comment of `_BUILDER_SYSCALLS` in `normalbox/seccomp/__init__.py`
  states how each of them came into the list. The default profile of
  Docker limits them as follows:
  - The default profile has no rule for `pivot_root`, so it never
    allows it.
  - The default profile allows `mount`, `sethostname`, `setns`,
    `umount2` and `unshare` only to a container that has the capability
    `SYS_ADMIN`.
  - The default profile allows `clone` to a container that lacks the
    capability only when the call creates no namespace.
- It makes the system call `keyctl` fail with the error `ENOSYS`, and
  not with the error `EPERM` of the default profile. The comment of
  `_BUILDER_KEYCTL_RULE` in `normalbox/seccomp/__init__.py` states the
  reason.

`start` pulls the release of BuildKit that the tag names at the time of
the build, so a build can run a release that is later than v0.35.1. A
later release can need a system call that the profile of the builder does not
allow. The profile makes that system call fail with the error `EPERM`
(`defaultErrnoRet` of the profile), so `start` fails at the build.
["A new release of BuildKit"](development.md#a-new-release-of-buildkit)
states how a person who changes normalbox allows the system call.
