# normalbox-hosttools

This repository holds the host tools of normalbox. The tools consist of
the command `bin/normalbox` and the files of this repository that the
command uses, such as the layers of the images and the seccomp profile.

normalbox runs a workspace in 1 container, which is called the box. The
box runs the programs of the workspace and an app. The app is the program
that the user operates in a browser window on the host, such as VS Code
(`code serve-web`). The app therefore reaches the host only through the
browser, which treats the page as untrusted. normalbox starts that
browser with its app gateway as the proxy.
[docs/app-gateway.md](docs/app-gateway.md) states which destinations the
gateway refuses, and what was checked.

normalbox is named after the normal suit of the Universal Century, the
timeline in which the TV anime *Mobile Suit Gundam* (Nippon Sunrise, 1979)
is set. The normal suit protects its wearer in vacuum. In the same way,
normalbox protects a user who works in a hostile environment, which is a
container where programs that the user does not trust run. The programs
work in the container as in a normal development environment. The name
does not mean that the container is not isolated.

## Where to run the tools

The tools decide the settings of the container, such as mounts,
capabilities and the seccomp profile. An attacker in the box who can
change the tools can therefore escape the container. Follow these rules:

- Run the tools only from a clone that no program in a box can write. Do
  not run them from a clone inside a workspace, such as a submodule. A
  clone inside a workspace is for development only.
- Update the clone on the host only after a person reviews the diff.
- Do not run a file of a workspace on the host. The tools read
  `.normalbox/config.yaml` of a workspace only as data, and they
  validate it.

## Supported platforms

- Linux, including WSL2 on Windows.

normalbox needs no hypervisor such as KVM.

## Requirements on the host

- Python 3.11 or later with PyYAML (`python3-yaml` on Debian and Ubuntu).
- systemd with the user manager, and the session bus of the user
  (`dbus-user-session` on Debian and Ubuntu).
- Docker Engine with the plugins Docker Compose and Docker Buildx. The
  containers of a run have no privileges on this daemon, except the
  containers that load the egress limits ([docs/egress.md](docs/egress.md)).
  The builder of the image of a workspace is a rootless BuildKit in a
  container that exists only during a build.
  "Requirements" in [docs/builder.md](docs/builder.md) states what it
  needs from the daemon and the kernel.
- A kernel that supports nftables with the hook `egress` of the family
  `netdev`.
- Chrome or Chromium. In WSL, the tools start Chrome of Windows, and start
  the window of the app through `powershell.exe`.
- In WSL, `wsl.exe` and `setpriv` of util-linux. The tools start a
  `wsl.exe` of their own, so that the window of the app stays open after
  the terminal that ran `start` closes.
- `xdg-open` that opens your default browser. Without it, a site that a
  new window or a new tab of the app tries to load is not opened.

## Getting started

1. Clone this repository on the host, as the section "Where to run the
   tools" describes.
2. Write `~/.config/normalbox/trust.yaml`, which registers the workspace
   and gives it a flavor:

   ```yaml
   flavors:
     default:
       app: vscode
   workspaces:
     my-project:
       path: /home/me/src/my-project
   ```

3. Write `.normalbox/Dockerfile` in the workspace. The image needs the
   commands that the tools run in it, and a Unix user with the uid of the
   Unix user of the host:

   ```dockerfile
   FROM debian:trixie-slim
   ARG HOST_UID
   RUN apt-get update \
       && apt-get install -y --no-install-recommends ca-certificates curl \
       && rm -rf /var/lib/apt/lists/*
   RUN useradd -m -u "${HOST_UID}" dev
   ```

4. Write `.normalbox/config.yaml` in the workspace, which chooses that
   Unix user:

   ```yaml
   user: dev
   ```

5. Start the workspace, and open the window of the app:

   ```
   bin/normalbox start /home/me/src/my-project --open
   ```

## References

- [docs/commands.md](docs/commands.md): the subcommands, the options and
  the environment variables.
- [docs/supervisor.md](docs/supervisor.md): how the supervisor runs a
  workspace, and how normalbox cleans up after a run.
- [docs/trust.md](docs/trust.md): `trust.yaml`, the features, the flavors
  and the settings of the features.
- [docs/app-gateway.md](docs/app-gateway.md): the proxy that connects
  the window to the app, and the destinations that it refuses.
- [docs/egress.md](docs/egress.md): the limits of the addresses that
  the box and the builds connect to.
- [docs/builder.md](docs/builder.md): the container that builds the
  image of a workspace.
- [docs/link-hook.md](docs/link-hook.md): how the pages of the app are
  kept on the app, and the callbacks of sign-ins.
- [docs/sidecar.md](docs/sidecar.md): the containers that relay
  connections to the box, and their image.
- [docs/workspace.md](docs/workspace.md): the files that a workspace keeps
  in `.normalbox/`.
- [docs/dind-host.md](docs/dind-host.md): 1 way to set up the host for
  the feature `dind`.
- [docs/design.md](docs/design.md): the threat model, the risks that
  normalbox accepts, and the alternatives that it did not take.
- [docs/development.md](docs/development.md): the tests and the checks.

## License

The host tools are under the MIT License in [LICENSE](LICENSE).
`normalbox/seccomp/docker-default.json` is a file of Moby, and is under
the Apache License 2.0 in
[normalbox/seccomp/LICENSE](normalbox/seccomp/LICENSE).
