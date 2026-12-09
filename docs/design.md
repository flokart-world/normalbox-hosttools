# Design decisions

This document records the following things, which the code and the
other documents do not show:

- The threat model.
- The risks that normalbox accepts.
- The roles of the image and of the volumes.
- The alternatives that normalbox did not take, and the reasons.

This document uses the terms that the README defines, such as the box.

## Threat model

### What normalbox protects

An attacker is anyone who controls a program in the box, for example
through a prompt injection into an AI agent, or through a malicious
dependency of the workspace. An attacker must not be able to do the
following:

- Run code on the host.
- Read the credentials that the host keeps, such as the credentials of
  git, Docker and SSH, and the tokens of services.
- Reach the containers, the databases and the app of another
  workspace.

### Assumptions

- The box shares the kernel with the host.
- The containers of a run have no privileges, and they run on the
  rootful Docker Engine of the host. The only exception is each container
  that loads the egress limits. [egress.md](egress.md) describes the
  limits. The container runs as root with the capability `NET_ADMIN` and
  no other capability, runs only `nft`, and ends after the load. An
  attacker can be root in the box, with the capabilities that Docker
  keeps by default, without `NET_RAW`.
- The kernel of the host supports nftables with the hook `egress` of the
  family `netdev`. The egress limits need this hook.
- A builder of the workspace builds the image of the workspace. The
  builder is a rootless BuildKit in a container on that daemon, and the
  container exists only during a build. The container is not privileged,
  but it has a seccomp profile that allows more system calls than the
  default profile of Docker, and it has neither the AppArmor profile nor
  the masked paths of Docker. [builder.md](builder.md) describes the
  container. The builder does not grant the entitlement
  `security.insecure` of BuildKit, so a build of a workspace cannot run
  a privileged step. "Dockerfile" in [workspace.md](workspace.md) states
  what a build cannot reach.
- The host runs systemd with the user manager.
- The app runs in the box, and the user operates it in a window of
  Chrome in app mode.
- Chrome sends each connection of the profile of the workspace to the
  proxy that normalbox starts it with, which is the app gateway.
- The supervisor can connect to the address of the box in a bridge
  network of Docker. The app gateway needs this connection.

  "What was checked" in [app-gateway.md](app-gateway.md) states which
  parts of these 2 assumptions were checked.

### What normalbox does not protect

- A vulnerability of the kernel.
- A vulnerability of the browser, because the browser is the last
  boundary.
- Data that leaves the box. A program in the box can send data to any
  public address, to a granted upstream, and in a lookup of a name.
- What the user handles in the app, such as an open file or a secret
  that the user types in the terminal. An attacker can see it.
- What the user takes out of the browser, such as a downloaded file or
  the clipboard.
- A link of an external scheme that the user allows in the dialog of
  Chrome.
- A credential that the user puts in the box, such as the sign-in of
  Claude Code. An attacker can read it and use it.
- The availability of the host. normalbox sets no limit on the memory,
  the processes or the disk space that the containers of a run use.

## Accepted risks

- A program in the terminal of the box can write any text to the
  clipboard of the host with OSC 52, right after the user presses a key
  or a button of the mouse. If the user pastes that text into a
  terminal of the host, the text can run there. The box still cannot read
  the clipboard.
- A page that the box changed can open 1 URL of its choice in the default
  browser for each action of the user. normalbox does not show the URL
  for a check.
- A page can open 1 link of an external scheme, such as mailto, without
  an action of the user.
- normalbox does not stop a download that a page of the app starts
  without an action of the user. Section 4.6.6 of the HTML standard,
  "Downloading resources", lets a browser stop a download that can be
  hostile, and that section has no step that requires an action of the
  user. It was not checked whether Chrome stops such a download. If
  Chrome does not stop it, a file with the content that the page chooses
  appears in the directory where Chrome saves the downloads of the
  profile.
- While a relay of a callback runs, any program or page on the host can
  reach the program in the box that listens on the port.
- Any program on the host can connect to a forwarded port, and so can
  any page that a browser on the host shows. The user forwards each port
  explicitly with `forward`.
- Through a forwarded port or the port of a relay of a callback, an
  attacker can do the following with the services on the other ports of
  `localhost` and `127.0.0.1` that the user is signed in to in the
  default browser:
  - Read their cookies, including the cookies with `HttpOnly`, because
    the browser sends them with each request to such a port.
  - Set and change their cookies.
  - Send requests that carry their cookies, including the cookies with
    `SameSite`, to a service on another port. The page cannot read the
    response of another origin, but the service acts on the request. The
    page can read a WebSocket of a service that does not check the
    `Origin` header.

  The attacker can do so for the following reason. Each of these 2 kinds
  of port is a port of `127.0.0.1` of the host, and a program in the box
  answers on the port. The attacker can make the default browser load a
  page from the port, for example with a URL that the link hook gives to
  `xdg-open`, or with a redirect from a public site. In the default
  browser, that page has the host name `localhost` or `127.0.0.1`. A
  browser separates cookies by the host name and not by the port
  (section 8.5 of RFC 6265), and a site in the rules of `SameSite`
  cookies does not include the port ("same site" in the HTML standard).
  So the page shares its cookies and its site with the services on the
  other ports of that host name.

  The app has no such port, because the box publishes no port. A relay
  of a callback exists only for a workspace that `trust.yaml` grants a
  callback site to, and only while a program in the box listens on the
  port.
- Any program in the network namespace of the supervisor can connect to
  the address of the box in the network of Docker, as the app gateway
  does. On a Linux host, that includes a page in any browser of the
  host. This is so for each port that a program in the box listens on at
  that address, such as the port of the app. So an attacker can make the
  default browser load a page from the box at
  `http://<address>:<port>/`. The host name of that page is the address,
  so the cookies and the site of `localhost` do not apply to it. "What
  was checked" in [app-gateway.md](app-gateway.md) states what was not
  checked about such a page.
- On WSL, when Chrome on Windows permits the app as a server, an
  attacker can receive an answer that Chrome computes from the
  credentials of the user of Windows. The window of the app is a window
  of Chrome on Windows, and the attacker controls the app. So the app can
  send a challenge of the scheme `Negotiate` or `NTLM` to Chrome, and
  Chrome answers the challenge of a permitted server without a question
  to that user. The source of Chromium at the commit
  03768130ff041b65ae5b9ec12e4f1902756ffb44, which is the tag
  158.0.8127.107, states the following about the permitted servers:
  - The policy `AuthServerAllowlist` of Chrome lists them. Without the
    policy, Chrome answers only a server that it detects as a server of
    the intranet (the description of the policy in
    `components/policy/resources/templates/policy_definitions/HTTPAuthentication/AuthServerAllowlist.yaml`).
  - On Windows, Chrome asks Windows for the policy of the action
    `URLACTION_CREDENTIALS_USE` for the URL. Chrome answers when that
    policy is `URLPOLICY_CREDENTIALS_SILENT_LOGON_OK`. Chrome also
    answers when that policy is
    `URLPOLICY_CREDENTIALS_CONDITIONAL_PROMPT` and Windows places the
    URL in the zone "Local Machine" or "Local Intranet"
    (`net/http/url_security_manager_win.cc`). The settings of Windows
    give each zone its policy.

  Windows places a site in the zone "Local Intranet" by the following
  rules ("The Intranet Zone",
  https://learn.microsoft.com/en-us/archive/blogs/ieinternals/the-intranet-zone):
  - The host name of the site has no period. The name of the app has a
    period, so this rule does not apply to the app.
  - The user or an administrator maps the site to the zone.
  - The proxy settings of Windows bypass the proxy for the site, with a
    fixed list or with a script.

  These rules place the app in that zone only when a setting of the
  user or of an administrator does so, for example a mapping or a bypass
  of the proxy for `*.localhost`. The checked documents do not state
  where Windows places a name under `localhost`, and this was not
  checked on Windows, so Windows can place the app in that zone for
  another reason. normalbox does not read these settings.
- A page of the profile can connect to any port of a public address
  through the app gateway. The egress limits let the box connect to any
  port of a public address too, so a limit of the ports in the gateway
  alone would not stop an attacker.
- The egress limits do not cover the containers on the DinD of a
  workspace with the feature `dind`. An attacker in the box starts such
  a container, and the setup of the host decides what it reaches. "What
  the limits do not cover" in [egress.md](egress.md) lists this and the
  other paths.
- The box resolves each name that the host resolves, including a name
  of the LAN, and a build step can send any packet to port 53 of the
  name servers of the host. "Names" in [egress.md](egress.md) states the
  reasons.
- An attacker can do on a Git hosting service, such as GitLab, whatever
  the keys in the ssh-agent that the flavor chooses allow. So the agent
  must hold only the keys of the services that the programs in the box
  may use.
- An attacker can prevent the user from using the ssh-agent in the
  following ways:
  - The attacker removes the keys. The user must then add the keys
    again.
  - The attacker locks the agent with a passphrase that the user does
    not know. A locked agent signs nothing until a client unlocks it
    with the same passphrase, so the user cannot unlock it.

  The attacker can do so because the box gets the socket of the agent,
  and normalbox does not filter the requests to the agent. The protocol
  of the agent has requests that add a key, that remove the keys, and
  that lock the agent with a passphrase (sections 5.2, 5.4 and 5.7 of
  RFC 9987).
- An attacker can do on an upstream whatever the secret of the upstream
  allows. The proxy adds the secret to each request that carries the
  token for the proxy, and the box has the token. So a secret must allow
  only what the programs in the box may do.
- An attacker in the box can use a vulnerability in the parts of the
  kernel that need a capability in a user namespace, such as netfilter
  in a network namespace. The seccomp profile of the box lets a program
  create user, PID and network namespaces, because the sandbox of
  Chromium needs them. A program has every capability in a user
  namespace that it creates (`user_namespaces(7)`), so a program in the
  box has the capabilities that these parts need in a user namespace of
  its own. If the box had the default seccomp profile of Docker, an
  attacker in the box could not use such a vulnerability, because that
  profile of Docker Engine 29.10.1 lets only a program with the
  capability `SYS_ADMIN` create a namespace, and the box does not have
  that capability.
- An attacker can write the files of the workspace, because the box
  mounts the directory of the workspace from the host. git on the host
  runs the command of `core.fsmonitor` in `.git/config` of the workspace,
  and the hooks in `.git/hooks` or in the directory of `core.hooksPath`.
  So git that runs on the host in the directory of the workspace can run
  a program of the attacker on the host.

  The same applies to each other program on the host that takes
  commands or settings from the files of the workspace, for example a
  build tool that runs the scripts of the workspace, or an editor or an
  AI agent that reads its settings from the directory of the workspace.
  Each such program decides whether it asks the user first.
- An attacker is root in the box. When the attacker also runs a program
  on the host as the user, for example through git on the host, the
  attacker can become root on the host. This is possible because the box
  mounts the directory of the workspace from the host. The daemon is
  rootful, so a file that root of the box creates there belongs to root
  of the host. Root of the box also has the capability `MKNOD`. So the
  attacker can create the following in the directory of the workspace:
  - A file of root with the set-user-ID bit. A program on the host that
    runs this file runs it as root.
  - A device node, such as the node of a disk of the host, with a mode
    that lets each user open it.

  The mount options `nosuid` and `nodev` make a file system ignore the
  set-user-ID bit and the device nodes (`mount(8)`). So the file system
  that holds the directory of a workspace should have these 2 options.
- normalbox pins no release of the entries of the following list, and
  does not check a release before its use. A pull or a build takes the
  release that the publisher gives at that time. So a malicious release
  of an entry runs where the entry states:
  - The image `nginx:alpine` of Docker Hub runs as the credential
    proxy, which holds the secrets of the upstreams.
  - The image `moby/buildkit:rootless` of Docker Hub runs as the
    builder.
  - The image `alpine:3` of Docker Hub and its packages run in the
    container that loads the egress limits, as root with the capability
    `NET_ADMIN`, and in the sidecars.
  - The tools that the features install in the image of the workspace,
    such as VS Code and Claude Code, run in the box.

  "Releases" in "Alternatives not taken" states why normalbox does not
  pin a release.
- The components that normalbox relies on, such as Chrome and WSL, do
  not guarantee that a window of the app closes when the supervisor ends.
  No link hook handles the pages of a window that stays open, so a page of
  the app in it can load any site in the profile of the workspace. The
  guarantee is missing in the following cases:
  - On Linux, when the supervisor is killed, for example with SIGKILL.
    The window closes only by a behavior of Chrome, and a later release of
    Chrome can change this behavior. Chrome 158.0.8127.107 on Linux closed
    its windows and exited after the supervisor was killed. The supervisor
    starts Chrome with a DevTools pipe, and only the supervisor holds the
    file descriptors of the other side of the pipe.
    When the supervisor is killed, the kernel closes these file
    descriptors, and the pipe is disconnected. In the source of Chromium
    at the tag 158.0.8127.107, Chrome runs
    `ChromeDevToolsManagerDelegate::CloseBrowserSoon` when a read from
    the pipe fails or returns end-of-file
    (`chrome/browser/devtools/remote_debugging_server.cc` and
    `content/browser/devtools/devtools_pipe_handler.cc`). The change of
    Chromium that added this behavior states its reason. When the pipe of
    a browser that a program controls is disconnected, no way to control
    the browser is left, so the browser shuts down normally ("Disconnected
    DevToolsPipeHandler closes the browser", commit position 827457,
    https://chromium-review.googlesource.com/c/chromium/src/+/2536354).
  - On WSL, when the virtual machine of WSL stops, for example at
    `wsl --shutdown`. The window closes when the bridge or its standard
    input ends. The source of WSL does not show that either of them ends
    when the virtual machine stops. So it is not known whether the window
    always closes.
    In a check with WSL 3.0.5.0, the window closed at `wsl --shutdown`.
    "Risk of a window of the app that stays open" in
    [supervisor.md](supervisor.md) describes the details.

## Images and volumes

- The image decides the releases of the tools, in the same way as it
  decides the releases of the packages of apt. A build of the image
  updates them. So no feature has a setting that selects the release of
  its tool.
- A volume keeps only what must stay when the container is created again,
  such as `~/.claude`, `~/.ssh`, and the servers and the extensions that
  VS Code downloads.
- The home directory is not a volume, because of the following reasons:
  - Docker copies the content of the image into a named volume only when
    the volume is empty. So what the Dockerfile puts in the home
    directory, such as rustup, would stay as it was when the volume was
    created.
  - A change that a program in the box makes in the home directory would
    stay after the container is created again.
- normalbox does not stop a tool in the box from updating itself,
  because the user decides whether to stop such updates.

## Alternatives not taken

### Containers and grants

- **A compose file of the workspace.** A rootful daemon mounts any path
  of the host that a compose file names.
- **A name of a workspace from the name of its directory.** An attacker
  could create a directory with the name of another workspace elsewhere
  and receive its grants, such as its upstreams, its DinD and its
  directory in `projects/`.
- **A grant of the feature `dind` to each workspace in `trust.yaml`.**
  The user who starts the DinD of a workspace in
  `configurations.dind.root` grants the feature already.
- **Syntax of substitution in a string of `env`.** A generated value is
  a mapping, such as `{from: proxy_token}`, so no value needs an escape.
- **The names of the variables of the proxy token in `trust.yaml`.**
  `config.yaml` can give the proxy token to a variable of any name, such
  as `GITLAB_TOKEN`. The proxy relays the token only to the upstreams
  that `trust.yaml` grants, so the name of the variable does not change
  what the token reaches.
- **Checks of the settings of the features in the code that reads
  `trust.yaml`.** Each feature checks its own settings, such as the
  types of the values, because only the feature knows what the file that
  it writes accepts. For example, the feature `git` checks the values
  that it writes to `/etc/gitconfig`.

### Cleanup

- **Reading `config.yaml` in the cleanup to find the features to clean
  up.** An attacker can change `config.yaml` during the run. So the run
  records its features in the state directory of the workspace at its
  start, and the cleanup reads that record.
- **A record of the values of `trust.yaml` at the start of a run, for
  the cleanup of what the run left.** [supervisor.md](supervisor.md)
  states which `trust.yaml` each cleanup reads. Such a record would need
  to replay all features and their settings in the global scope, but
  only each feature knows the form of its settings.

### Builds

- **A build on the daemon of Docker.** An attacker in the box can write
  the Dockerfile of the workspace, and a build on the daemon gives the
  Dockerfile the following things:
  - `ADD <url>` fetches the URL in the network namespace of the daemon.
    The default driver of Buildx "uses the BuildKit server components
    built directly into the Docker Engine"
    (https://docs.docker.com/build/builders/drivers/docker/), and
    BuildKit fetches the URL in its own process (`source/http/source.go`
    of BuildKit v0.35.1, which `go.mod` of Docker Engine 29.10.1 names).
    So a build can read a service on the loopback interface of that
    namespace.
  - `FROM` and `COPY --from` read each image of the daemon. The daemon
    has the images of the other workspaces.
  - A cache mount of `RUN --mount=type=cache` is shared by every build on
    the daemon that names the same id.
- **A builder that stays while the workspace runs.** No program uses the
  builder between 2 builds.
- **The `docker-container` driver of Docker Buildx.** The driver starts
  BuildKit in a privileged container (`driver/docker-container/driver.go`
  of Buildx v0.39.1). normalbox starts the container itself, so that the
  container gets the capabilities and the seccomp profile that
  [builder.md](builder.md) states.
- **`--no-cache` for `--rebuild`.** The state of the builder holds more
  than the layers, such as the cache mounts, and an attacker can write
  them in 1 build for a later build to read. `--rebuild` discards the
  whole state, so it does not depend on which parts of the state the
  option makes a build ignore.

### Releases

- **Pinned releases of the programs and the images that a run uses,
  such as VS Code and nginx.** A pinned release does not receive the
  fixes of vulnerabilities.
- **A minimum age of the releases that a run uses.** The minimum age
  would make a run wait until a malicious release is withdrawn, but it
  would not work for the following reasons:
  - The update service of VS Code gives the time of the build, not the
    time of the release. For example, the update service gives
    2026-11-07 for the build of 1.145.3, and the release of 1.145.3 on
    GitHub was published on 2026-11-10, 3.7 days later. So a minimum age
    of 3 days would not have delayed 1.145.3.
  - A minimum age selects a release from the list of the releases that
    the update service gives (`/api/commits/stable/<platform>`). When the
    publisher stops the distribution of a release, for example because
    the release is malicious, it is not known whether the release leaves
    that list.
  - Docker Hub gives only the current digest of a tag, and not the
    earlier digests. So the tools would have to record each digest that
    a run saw, with the time of its push. A run could select only a
    digest that an earlier run had recorded, so the delay would depend on
    how often runs start.
- **A mode that works offline.** Most of the work in a box needs the
  network.
- **Giving the commit of VS Code to the container in `environment` of
  the file of Docker Compose.** The CLI of VS Code in the image and the
  server that the CLI downloads must have the same commit. The build
  installs the CLI of the commit and sets the same commit in `ENV` of
  the image, so the image holds 1 value for both.

### Secrets

- **The secrets of Docker Compose.** normalbox does not use them
  because of the following reasons:
  - A secret from a file is a bind mount, and the container sees the
    owner and the mode of the file on the host. So a worker of nginx
    that does not run as the owner cannot read a file with mode 0600.
  - A secret from an environment variable is a file in the writable
    layer of the container. The copy stays on the disk until the
    container is removed.
- **A `config_dir` of the feature `claude` that every workspace can
  write.** A workspace that writes `CLAUDE.md` or the transcripts of
  another workspace can give instructions to the AI of another
  workspace. A workspace that writes `settings.json` can add a hook that
  Claude Code of another workspace runs as a command.
- **`ssh-add -h`.** The keys in the agent are already limited to the
  hosts that the programs in the box may use.

### The network of the box

- **A setting that allows a private address to the box.** An example of
  its use is a Git server of the LAN that the box reaches over SSH. No
  workspace needs such an address so far. An upstream of the credential
  proxy can already have a private address.
- **An internal network of Docker for the box.** Such a network has no
  route to a public address either, and the programs in the box need
  public sites, such as package registries.
- **The capability `NET_RAW` for the box.** "The rules of the box" and
  "The rules of the builder" in [egress.md](egress.md) state why the box
  runs without it.
- **Rules in the network namespace of the host.** They need root on the
  host, and the user who runs normalbox needs only the access to Docker.
- **An exception in the rules for the DNS servers that the embedded DNS
  server of Docker forwards to.** The checked pages of the Docker
  documentation do not state where a container shows these servers.
  "Names" in [egress.md](egress.md) states when the rules reject the
  lookups.

### The app

- **A published port of Docker for the app.** The app would be a port
  of `127.0.0.1` of the host, with the consequences that "Accepted
  risks" lists for a forwarded port. An attacker can always make the
  default browser load a page from the port of the app, but a forwarded
  port exists only when the user creates it.
- **A link hook that refuses the URLs of the loopback interface.** The
  hook does not see a redirect in the default browser. An attacker can
  give the hook the URL of a public site, and that site can redirect the
  browser to a port of `127.0.0.1`.
- **A sidecar for the connections of the window to the app.** The relay
  of a callback starts a container for each connection. 1 load of the
  workbench of VS Code 1.149.1 made about 100 connections to the app.
- **A setting that allows a private address to the profile.** No use of
  the profile needs such an address so far.
- **Removing the challenges of the schemes `Negotiate` and `NTLM` from
  the responses in the app gateway.** The gateway reads only the
  responses to the requests with an `http` URL. The WebSockets of the
  app use a tunnel to the app, and the gateway does not read the bytes
  of a tunnel. So the gateway cannot remove a challenge that the app
  sends in the handshake of a WebSocket. The source of Chromium at the
  commit that "Accepted risks" names shows the following, and it was
  read and not run:
  - The handshake of a WebSocket accepts a response with the status 401
    for the authentication
    (`net/websockets/websocket_basic_handshake_stream.cc`).
  - The same transaction handles an ordinary request and the handshake
    of a WebSocket, and it handles the challenge of each response
    (`ForWebSocketHandshake` and `HandleAuthChallenge` in
    `net/http/http_network_transaction.cc`).

  By this reading, Chrome treats a challenge in the handshake in the
  same way as the challenge of an ordinary request. Then the conditions
  that "Accepted risks" states for a challenge from a server also decide
  whether Chrome answers a challenge in the handshake, and the removal
  would not stop an attacker.
- **An existing proxy program in place of the app gateway, such as Squid
  or tinyproxy.** normalbox does not add a proxy program to the
  requirements on the host. The gateway also needs only a small part of
  what such a program does. A page of the box can send requests to the
  proxy, so each other part of the program adds code that can have a
  vulnerability in the reach of an attacker. The code of the gateway is
  in that reach too, so the gateway accepts only 2 forms of a request
  and relays 1 request on each connection. No existing program was
  tried.
- **Changes to the files of the Chrome profile, such as `Preferences`.**
  Chrome manages these files, and their form can change between
  releases.
- **The settings of the workspace (`.vscode/settings.json`) for the
  defaults of the extension that normalbox installs in VS Code.**
  [features/vscode.md](features/vscode.md) describes the extension. The
  settings of the workspace override the user settings, and the user
  could not change them back.

### Links

- **An extension of Chrome for the link hook.** Branded Chrome 137 and
  later has no `--load-extension` ("PSA: Removing `--load-extension`
  flag in Chrome branded builds",
  https://groups.google.com/a/chromium.org/g/chromium-extensions/c/1-g8EFx2BBY).
- **The port of remote debugging for the link hook.** The box can reach
  the port.
- **Handling the links of VS Code inside VS Code, for example in the
  extension that normalbox installs in VS Code.** VS Code runs in the
  box, so an attacker can change how VS Code opens a link.
- **`docker exec` for the relay of a callback.** `docker exec` runs a
  program from the files of the box, in every namespace of the box, so
  an attacker in the box can replace the program. A sidecar runs a
  program of its own image, and joins only the network namespace of the
  box.
- **A published port of Docker for the relay of a callback.** Docker
  sends the connections of a published port to the address of `eth0` of
  the box. The program in the box that receives a callback listens on
  `127.0.0.1`, so it does not receive these connections.

### Forwards of ports

- **A forward that runs in the foreground.** The benefit of such a
  forward is that it closes when the user stops the command. However, a
  forward stays open while the workspace is in use, so this benefit does
  not apply. Such a forward also gives no way to delete or to list the
  forwards.
- **A column of the state of the relay in the list.** While the
  workspace runs, a relay stops only on a failure, and the warning of
  each connection reports the failure.
- **Monitoring of the sidecars.** When the box stops, the workspace
  stops. When only a sidecar ends, the warning of each connection tells
  the user, and the user can delete the forward with `-d` and create it
  again with `-c`.
- **A summary of the warnings in the reply of `forward`.** `status` and
  the log show them.
- **A sidecar that waits with a finite `sleep` or with
  `tail -f /dev/null`.** POSIX.1-2024 requires `sleep` to accept values
  up to 2147483647 seconds (the RATIONALE of `sleep`), and leaves it
  unspecified whether `tail` ignores `-f` for a file that is not a FIFO,
  a pipe or a regular file (the option `-f` of `tail`).

### Commands

- **A service of the user manager for the supervisor.** Its output goes
  to the journal. A parent that follows the log and shows it can show
  the progress of Docker only in the plain mode, and not in the mode for
  a terminal.
- **`systemd-run` with `--pipe` or `--pty`.** `systemd-run` with such an
  option waits until the service ends, so `start` cannot return when the
  workspace is ready.
- **Replacing the process of normalbox with `systemd-run --scope` by
  `execve(2)`.** After the `execve(2)`, the process is `systemd-run`, so
  normalbox cannot receive the error when the scope is not created, and
  the user sees only the error text of systemd. The lock of the
  workspace is a lock on an open file description, so the `execve(2)`
  would also have to pass its file descriptor to the command.
  systemd-run(1) of systemd v257.13 does not state that the command
  inherits the file descriptors.
- **The supervisor as a child of `systemd-run --scope`.** It receives
  the error, but `start`, which uses a fork and a pipe for the ready
  state, would need a new process and a way to pass its conditions.
- **`KillMode=mixed`.** systemd.kill(5) defines that this mode sends
  SIGTERM to the main process, and a scope has no main process. So no
  process receives SIGTERM, and every process receives SIGKILL.
