# normalbox-hosttools

normalbox provides an isolated environment in which the user can run
programs that the user does not trust. normalbox-hosttools is the set of
tools with which the user starts and stops such an environment on the
host.

The tools consist of the command `bin/normalbox` and the files that the
command uses, such as the layers of the images and the seccomp profile.

The environment is a container that runs a workspace, and it is called
the box. The box runs the programs of the workspace and an app. The app
is the program that the user operates in a browser window on the host,
such as VS Code (`code serve-web`). The app therefore reaches the host
only through the browser, which treats the page as untrusted. normalbox
starts that browser with its app gateway as the proxy.
["The destinations that the gateway connects to"](docs/app-gateway.md#the-destinations-that-the-gateway-connects-to)
states which destinations the gateway reaches.

normalbox is named after the normal suit of the Universal Century, the
timeline in which the TV anime *Mobile Suit Gundam* (Nippon Sunrise, 1979)
is set. The normal suit protects its wearer in vacuum. In the same way,
normalbox protects its user from the programs in the box, which can be
hostile. Those programs work in the box as in a normal development
environment. The name does not mean that the box is not isolated.

## Where to run the tools

The tools decide the settings of the container, such as mounts,
capabilities and the seccomp profile. A program in the box that can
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
  plugins must be in a directory of the system, as
  ["The configuration of the Docker client"](docs/commands.md#the-configuration-of-the-docker-client)
  states. The daemon must run on the host, in the PID namespace and on
  the file system of normalbox. The daemon and the kernel must meet
  [the requirements of the builder](docs/builder.md#requirements). The
  builder builds the image of a workspace.
  When the daemon has the setting `dns`, each of its servers must have a
  public address, as ["Names"](docs/egress.md#names) states.
  The daemon must give each container an address that is not public.
- A kernel that supports nftables with the hook `egress` of the family
  `netdev`. The egress limits need this hook.
- Chrome or Chromium, without a policy or an extension that overrides
  the proxy that the tools start the browser with. In WSL, the tools use
  only Chrome of Windows.
  The policy `RemoteDebuggingAllowed` of Chrome must not be false, as
  ["While the hook does not work"](docs/link-hook.md#while-the-hook-does-not-work)
  states.
- In WSL, `powershell.exe`, `wsl.exe` and `setpriv` of util-linux. The
  tools start the window of the app through `powershell.exe`. The tools
  start a new `wsl.exe`, so that the window of the app stays open after
  the terminal that ran `start` closes.
- OpenSSL 3.0 or later, when an upstream has `access: intercept`. See
  ["Upstreams with `access: intercept`"](docs/trust.md#upstreams-with-access-intercept).
- `xdg-open` that opens your default browser. Without it, a site that a
  new window or a new tab of the app tries to load is not opened.
  It must meet [the requirements of `xdg-open`](docs/xdg-open.md).

## Getting started

1. Clone this repository on the host, as
   ["Where to run the tools"](#where-to-run-the-tools) describes.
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

The following documents describe how to use normalbox:

- [docs/commands.md](docs/commands.md): the subcommands, the options and
  the environment variables.
- [docs/trust.md](docs/trust.md): `trust.yaml`, the features, the flavors
  and the settings of the features.
- [docs/workspace.md](docs/workspace.md): the files that a workspace keeps
  in `.normalbox/`.
- [docs/dind-host.md](docs/dind-host.md): 1 way to set up the host for
  the feature `dind`.
- [docs/xdg-open.md](docs/xdg-open.md): the requirements of `xdg-open`
  of the host, and how to check them.

The following documents describe the design and the parts of normalbox:

- [docs/design.md](docs/design.md): the threat model, the risks that
  normalbox accepts, and the alternatives that it did not take.
- [docs/supervisor.md](docs/supervisor.md): how the supervisor runs a
  workspace, and how normalbox cleans up after a run.
- [docs/builder.md](docs/builder.md): the container that builds the
  image of a workspace.
- [docs/egress.md](docs/egress.md): the limits of the addresses that
  the box and the builds connect to.
- [docs/app-gateway.md](docs/app-gateway.md): the proxy that connects
  the window to the app, and the destinations that it reaches.
- [docs/terminal-output.md](docs/terminal-output.md): what normalbox
  removes from the output of Docker that it shows, and how a message of
  normalbox shows a text that a program in the box chose.
- [docs/link-hook.md](docs/link-hook.md): how the pages of the app are
  kept on the app, and the callbacks of sign-ins.
- [docs/sidecar.md](docs/sidecar.md): the containers that relay
  connections to the box, and their image.

The following document is for a person who changes normalbox:

- [docs/development.md](docs/development.md): the tests and the checks.

## License

The host tools are under the MIT License in [LICENSE](LICENSE).
`normalbox/seccomp/docker-default.json` is a file of Moby, and is under
the Apache License 2.0 in
[normalbox/seccomp/LICENSE](normalbox/seccomp/LICENSE).
