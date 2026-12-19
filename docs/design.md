# Design decisions

This document records the following things, which the code and the
other documents do not show:

- The threat model.
- The risks that normalbox accepts.
- The resources that stay even after the container is removed.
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

In addition to
[the requirements on the host](../README.md#requirements-on-the-host),
the design assumes the following conditions of the host and of Chrome:

- The box shares the kernel with the host.
- The Docker Engine of the host is rootful.
- When a page chooses the destination of a connection, Chrome sends the
  connection to the proxy that the command line of Chrome specifies.
- A process on the host can connect to the address of a container in a
  bridge network of Docker.
- The terminal that shows the output of normalbox reads UTF-8.

### The privileges of the containers

- normalbox starts no container as a privileged container of Docker
  (`--privileged`).
- A program in the box can be root in the box, with the capabilities
  that Docker keeps by default, except `NET_RAW` and `AUDIT_WRITE`.
  - ["The rules of the box"](egress.md#the-rules-of-the-box) states why
    the box runs without `NET_RAW`.
  - The box runs without `AUDIT_WRITE`, because a program that has this
    capability can write records to the audit log of the kernel
    (`capabilities(7)`), and `namespaces(7)` lists no namespace that
    separates that log.
- Each container that normalbox starts runs with the runtime `runc`,
  also when the daemon has another default runtime. A runtime can act on
  the environment variables of a container, and a program in the box
  chooses the variables of the image of the box. An example is the
  runtime of NVIDIA Container Toolkit. It gives a container the GPUs
  that the variable `NVIDIA_VISIBLE_DEVICES` names, and the variable can
  come from the Dockerfile ("Specialized Configurations with Docker" of
  NVIDIA). The daemon reserves the name `runc` for the runtime that it
  includes (`setupRuntimes` in `daemon/runtime_unix.go` of Docker Engine
  29.10.1), so the setting of the daemon cannot give the name to another
  runtime.
  This reason applies to the box. The other containers have the same
  runtime, so that no container of normalbox depends on the default
  runtime of the daemon.
  The feature [`gpu`](features/gpu.md) gives the GPUs through CDI. The
  daemon applies a specification of CDI that the host provides, and the
  variables of the container do not select the devices.
  normalbox currently provides no way to configure the runtime. So a
  host cannot run the containers of normalbox with another runtime, such
  as gVisor.
- Each container that loads the egress limits runs `nft` as root with
  the capability `NET_ADMIN` and no other capability.
  ["How the rules get into a namespace"](egress.md#how-the-rules-get-into-a-namespace)
  describes these containers.
- The credential proxy runs as the Unix user of the host, with no
  capability and with the option `no-new-privileges` of Docker. It can
  read the secrets of the upstreams of the workspace, and the private
  keys of the certificates of the hosts that it intercepts.
- The proxy of the app gateway runs as the user `nobody`, with no
  capability, with the option `no-new-privileges` of Docker and with a
  file system that is read-only. It mounts no path of the host.
- The container of the builder is not privileged, but it has a seccomp
  profile that allows more system calls than the default profile of
  Docker, and it has neither the AppArmor profile nor the masked paths
  of Docker.
  ["The container"](builder.md#the-container) describes it.

### What normalbox does not protect

- A vulnerability of the kernel.
- A vulnerability of a program that runs the containers or that builds
  the image, such as Docker Engine, containerd, runc or BuildKit.
- A vulnerability of the browser, because the browser is the last
  boundary.
- A vulnerability of a program outside the box that reads what a program
  in the box sends or writes. The other containers of the workspace and
  the host run such programs, for example nginx of the credential proxy
  and the Python interpreter that runs the tools.
- The environment variables of the image and of the container of the
  box. A program in the box chooses them through the Dockerfile and
  `config.yaml` of the workspace, and each program that uses the daemon
  can read them. So they are not trusted, and a program outside the box
  must ignore them. An example of a program that acts on them is a
  reverse proxy that routes the requests of a host name to the container
  whose variable `VIRTUAL_HOST` names it.
- The labels that [the image of the box can have](workspace.md#dockerfile).
  A program in the box chooses their values through the Dockerfile, so a
  program outside the box must ignore these labels too.
- Data that leaves the box. A program in the box can send data to any
  public address, to a granted upstream, and in a lookup of a name.
- What the user handles in the app, such as an open file or a secret
  that the user types in the terminal. A program in the box can read it.
- The safety of what the user takes from the box to the host, for
  example by a download or through the clipboard. normalbox does not
  check such content. A program in such content runs on the host when
  the user runs that program there. `box.log` is such content too. A
  terminal that shows the file obeys the control sequences in it.
- A link of an external scheme that the user allows in the dialog of
  Chrome.
- What the user gives to a page of the app in a dialog of Chrome, such as
  a file, a directory, a device or a shared screen. Chrome shows such a
  dialog when the page asks for it, and the page receives what the user
  selects.
- A profile of a workspace that the user or a program on the host
  changes, for example in the settings of Chrome or in the files of the
  profile. Such a change can remove a protection, and normalbox does not
  check the content of the profile. An example is the setting that
  allows the popups of a page, which
  ["What the hook relies on"](link-hook.md#what-the-hook-relies-on)
  describes.
- A setting of the host that removes a protection. normalbox relies on
  programs of the host, such as Chrome and Docker, and normalbox does
  not examine the settings that the host gives to these programs.
  Whether the host has such a setting is up to the user who manages the
  host. An example is the policy `DefaultPopupsSetting` of Chrome. On
  Linux, Chrome reads the policies of the machine from the directory
  `/etc/opt/chrome/policies` (`kPolicyPath` in
  `components/policy/core/common/policy_paths.cc` of Chromium
  158.0.8127.107). This directory is outside the profile of a
  workspace. The value 1 of the policy `DefaultPopupsSetting` allows the
  popups of each page (the description of the policy in
  `components/policy/resources/templates/policy_definitions/ContentSettings/DefaultPopupsSetting.yaml`).
  So rule 2 in
  ["What the hook relies on"](link-hook.md#what-the-hook-relies-on)
  does not hold on a host that sets this value.
- A Chrome that the user starts with the profile of a workspace in
  another way than with the commands of normalbox, for example from a
  shortcut. Such a Chrome has neither the app gateway nor the link hook.
  normalbox does not support this use of the profile.
- A container of a run that the user or another program starts or
  restarts in another way than with the commands of normalbox, for
  example with `docker restart`. normalbox loads the egress limits only
  during `start`, as
  ["How the rules get into a namespace"](egress.md#how-the-rules-get-into-a-namespace)
  describes, so such a container can run without them. normalbox does
  not support this use of the containers.
- The host from a program in the box that uses a device of the feature
  [`gpu`](features/gpu.md). The device gives the program a path to a
  driver in the kernel of the host, such as the driver of a GPU. A
  vulnerability of that driver is a vulnerability of the kernel.
- The host from the specifications of CDI that the feature `gpu` names.
  The host tools do not read a specification, so the user who manages
  the host decides its mounts, its devices and its hooks. A hook runs on
  the host, and can read the files of the image of the box.
  ["What the host trusts"](features/gpu.md#what-the-host-trusts)
  gives an example.
- The host from the programs on the DinD of a workspace with the
  feature `dind`. A program in the box controls the Docker daemon of the
  DinD. How far that daemon is isolated from the host is up to the user
  who sets up the host, as
  ["Requirements on the host"](features/dind.md#requirements-on-the-host)
  states.
- A container that has a public address, as
  ["Public addresses"](egress.md#public-addresses) defines it. The
  egress limits and the app gateway decide from the address alone
  whether they refuse a connection, so they allow each connection to
  such a container, for example to the box of another workspace. An
  example of a daemon that gives such addresses is one whose setting
  `fixed-cidr-v6` or `default-address-pools` holds a global IPv6 prefix.
  normalbox does not support such a daemon.
- A credential that the user puts in the box, such as the sign-in of
  Claude Code. A program in the box can read it and use it.
- The availability of the host. normalbox sets no limit on the memory,
  the processes or the disk space that the containers of a run use.
- On WSL, a path from Linux to Windows that the authors of normalbox do
  not know. WSL provides paths from Linux to Windows. An example is the
  sockets in `/run/WSL`, which a program on Linux uses to run a Windows
  program. Microsoft states that WSL "is not a security sandbox for
  running untrusted code", and that a distribution "is not a security
  boundary from the Windows host"
  (`doc/docs/technical-documentation/security.md` of WSL at the tag
  3.0.5). normalbox separates the box from the host with the mechanisms
  of the Linux kernel, such as the namespaces and seccomp.

  The authors found 1 path to Windows that a program in the box can use,
  and normalbox does not close it. WSL sets a program of its own as the
  core dump handler of the kernel (`EnableCrashDumpCollection` in
  `src/linux/init/main.cpp` of WSL at the tag 3.0.5). The kernel runs
  the handler as root in the initial namespaces for each process that
  ends with a core dump, also for a process in a container (core(5)).
  The handler sends the core dump to Windows (`CaptureCrash` in
  `src/linux/init/init.cpp`), and Windows writes it to a file
  (`WslCoreVm::CollectCrashDumps` in
  `src/windows/service/exe/WslCoreVm.cpp`). A program in the box chooses
  the path of the executable file of the process, and the name of the
  file on Windows holds that path. `CollectCrashDumps` replaces each
  character of the name with `_`, unless the character is a letter, a
  digit, `.` or `-`. So the program in the box cannot choose the
  directory of the file. When the number of the crash dumps in the
  directory has reached the limit of WSL (`MaxCrashDumpCount`), Windows
  deletes the crash dump that was written least recently, before it
  writes the new file (`EnforceFileLimit` in
  `src/windows/common/wslutil.cpp`). So a program in the box can create
  a file on Windows that holds the memory of the process that ended, and
  it can remove the earlier crash dumps.

  As far as the authors know, a program in the box can use no other
  path to Windows, for the following reasons:
  - WSL runs a Windows program through a connection to a Unix socket.
    The path of the socket is in `/run/WSL`, or the environment variable
    `WSL_INTEROP` holds it (`UtilConnectToInteropServer` in
    `src/linux/init/util.cpp` of WSL at the tag 3.0.5). normalbox does
    not mount `/run/WSL` in the box.
  - normalbox mounts a Windows drive in the box only when the workspace
    is on that drive. A program in the box cannot mount a file system,
    because the seccomp profile of the box allows the system calls that
    mount a file system only to a container that has the capability
    `SYS_ADMIN` (`normalbox/seccomp/docker-default.json`). Docker does
    not give that capability to a container by default
    (`daemon/pkg/oci/caps/defaults.go` of Docker Engine 29.10.1).
  - The box is not a privileged container, so Docker allows it only the
    devices of a fixed list (`daemon/pkg/oci/defaults.go` of Docker
    Engine 29.10.1) and the devices of the feature
    [`gpu`](features/gpu.md). `/dev/dxg`, through which a program uses
    the GPU of Windows, is not in the list. A workspace with the feature
    `gpu` can get `/dev/dxg`, as ["On WSL"](features/gpu.md#on-wsl)
    describes, and a program in the box then has this path to the
    kernel of Windows.
  - The seccomp profile of the box allows the system call `socket` only
    for the families that the profile lists, and vsock is not one of
    them (`normalbox/seccomp/docker-default.json`). The profile has only
    the native ABI of the architecture, for the reason that
    ["The seccomp profile"](builder.md#the-seccomp-profile) states.

  The authors know no document in which Microsoft lists these paths,
  and an update of WSL can add a path.

## Accepted risks

- A program in the terminal of the box can write any text to the
  clipboard of the host with OSC 52, right after the user presses a key
  or a button of the mouse. If the user pastes that text into a
  terminal of the host, the text can run there. The box still cannot read
  the clipboard.
- normalbox shows the output of the build on the terminal of the host
  that runs `start`. In that output, a build step can change the colors,
  move the cursor and erase lines, because the filter of the output
  passes the control sequences that a progress display needs. So a build
  step can erase or replace the text that `start` showed before, such as
  a warning.
  [terminal-output.md](terminal-output.md) describes the filter.
- A page that the box changed can open 1 URL of its choice in the default
  browser for each action of the user. normalbox does not show the URL
  for a check.
- Of the ways in which Chrome opens a page, the authors have examined
  only the ones that [link-hook.md](link-hook.md) lists. A way that the
  file does not list can let a page that the box changed open more than
  1 URL in the default browser for each action of the user.
- The link hook relies on Chrome to close a page. A page that Chrome
  does not close for the link hook can show another site in the profile
  of the workspace.
  ["What the hook relies on"](link-hook.md#what-the-hook-relies-on)
  describes this case.
- A page can open 1 link of an external scheme, such as mailto, without
  an action of the user.
- normalbox does not stop a download that a page of the app starts
  without an action of the user. Section 4.6.6 of the HTML standard,
  "Downloading resources", lets a browser stop a download that can be
  hostile, and that section has no step that requires an action of the
  user. So the standard does not guarantee that Chrome stops such a
  download. If Chrome does not stop it, a file with the content that the
  page chooses appears in the directory where Chrome saves the downloads
  of the profile.
- While a relay of a callback runs, any program or page on the host can
  reach the program in the box that listens on the port. A program in
  the box chooses the port, from 20000 to 29999. So the port can be one
  that a service of the host uses at another time. While the relay runs,
  a client of that service that connects to the port without a check
  that the service runs reaches the program in the box, and not the
  service.
- A firewall between the network of the host and the Internet does not
  protect a device of that network, including the host itself, from the
  box, because a connection of the box or of the app gateway starts
  inside that network and does not pass that firewall. The egress limits
  and the app gateway refuse no connection to a public address, and they
  decide whether an address is public from the address alone. An example
  of such a device is one on the LAN that has a global IPv6 address,
  behind a router that refuses the connections from the Internet.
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
  the address of the box in the network of Docker, as the proxy of the
  app gateway does. On a Linux host, that includes a page in any browser
  of the host. This is so for each port that a program in the box
  listens on at that address, such as the port of the app. So an
  attacker can make the default browser load a page from the box at
  `http://<address>:<port>/`. The host name of that page is the address,
  so the cookies and the site of `localhost` do not apply to it.
  normalbox does not limit the requests that such a page sends, for
  example to the loopback interface of the host or to the local network.
- Any program in the network namespace of the supervisor can also
  connect to the address of the proxy of the app gateway, and can use it
  as a proxy without the relay. So
  [the wait for the link hook](app-gateway.md#the-wait-for-the-link-hook)
  does not apply to such a program. The proxy gives the program the app
  and the public addresses, which the program reaches without the proxy
  too.
- On WSL, when Chrome on Windows permits integrated authentication with
  the app, an attacker can receive an answer that Chrome computes from
  the credentials of the user of Windows. With integrated
  authentication, Chrome answers a challenge of the scheme `Negotiate`
  or `NTLM` from a server without a question to that user. The window of
  the app is a window of Chrome on Windows, and the attacker controls
  the app, so the app can send such a challenge. The source of Chromium
  at the commit 03768130ff041b65ae5b9ec12e4f1902756ffb44, which is the
  tag 158.0.8127.107, states the following about the servers with which
  Chrome permits integrated authentication:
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
  of the proxy for `*.localhost`. These documents do not state where
  Windows places a name under `localhost`, so Windows can place the app
  in that zone for another reason. normalbox does not read these
  settings.
- A page of the profile can connect to any port of a public address
  through the app gateway. The egress limits let the box connect to any
  port of a public address too, so a limit of the ports in the gateway
  alone would not stop an attacker.
- The egress limits do not cover the containers on the DinD of a
  workspace with the feature `dind`. A program in the box can start such
  a container, and the setup of the host decides what it reaches.
  ["What the limits do not cover"](egress.md#what-the-limits-do-not-cover)
  lists this and the other paths.
- The box resolves each name that the host resolves, including a name
  of the LAN, and a build step can send any packet to port 53 of the
  name servers of the host. ["Names"](egress.md#names) states the
  reasons.
- The box of a workspace with the feature `ssh` reaches an ssh-agent of
  the host through [a filter](features/ssh.md#the-filter). An attacker
  gets each signature that this agent gives to a client, because the
  filter passes each request to sign and does not limit the data of the
  request. For example, when the agent does not limit the use of a key,
  the attacker can authenticate with the key to each SSH server that
  accepts the key and has a public address, and can sign a commit with
  the key. So the agent must hold only the keys that the programs in the
  box may use to sign any data.
- An attacker can do on an upstream whatever the secret of the upstream
  allows. The credential proxy adds the secret to each request that
  carries a token that the upstream accepts, and the box has the tokens.
  So a secret must allow only what the programs in the box may do.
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
- A program in the box can make the kernel of the host load a kernel
  module. The kernel runs the program of the setting `kernel.modprobe`
  when it requests a module, and that program inserts the module
  ("Documentation for /proc/sys/kernel/" of Linux 6.18). The kernel
  requests a module when a program asks for a part of the kernel that is
  not loaded, for example for a socket of an address family that has no
  handler (`__sock_create` in `net/socket.c` of Linux 6.18). The program
  in the box chooses only what it asks for, so the module is one that
  the host has. The module stays loaded after the box stops.
  On a host whose `kernel.modprobe` is the empty string, the kernel
  loads no module for such a request ("Documentation for
  /proc/sys/kernel/" of Linux 6.18).

  normalbox does not refuse these requests with the seccomp profile of
  the box, for the following reasons:
  - A program can also make such a request with a netlink message that
    creates a network device of a kind that has no handler
    (`rtnl_newlink` in `net/core/rtnetlink.c` of Linux 6.18). The
    message needs the capability `NET_ADMIN` in the network namespace
    of the program (`rtnetlink_rcv_msg` in `net/core/rtnetlink.c`). The
    seccomp profile of the box lets a program create user and network
    namespaces (`normalbox/seccomp/__init__.py`), and a program has
    every capability in the namespaces that it creates
    (`user_namespaces(7)`).
  - A seccomp filter evaluates only the arguments of a system call, and
    it cannot read the memory that a pointer in an argument refers to
    ("Seccomp BPF (SECure COMPuting with filters)" of Linux 6.18). So a
    filter cannot tell such a message from the other messages that the
    same system call sends.
- A program in the box or in a build step can use each system call and
  each socket family that the seccomp profile of its container allows.
  The seccomp profiles of the box and of the builder are the default
  profile of Docker with the changes that
  `normalbox/seccomp/__init__.py` makes. The authors have not compared
  each system call and each socket family that the default profile
  allows with the protections of normalbox. So a system call or a
  socket family that the default profile allows can let the program do
  what a protection of normalbox must prevent.
- A command that a program in the box wrote can run on the host as the
  user. This happens when a program on the host takes commands or
  settings from a path of the host that a program in the box can write.
  ["Paths that the box can write"](trust.md#paths-that-the-box-can-write)
  describes these paths, and the directory of the workspace is such a
  path.

  git is such a program. git on the host runs the command of
  `core.fsmonitor` in `.git/config` of a repository in such a path, and
  the hooks in `.git/hooks` of that repository or in the directory of
  `core.hooksPath`.

  Other examples are a build tool that runs the scripts of the
  workspace, and an editor or an AI agent that reads its settings from
  the directory of the workspace. Each such program decides whether it
  asks the user first.
- normalbox pins no release of the entries of the following list, and
  does not check a release before its use. A pull or a build takes the
  release that the publisher gives at that time. So a malicious release
  of an entry runs where the entry states:
  - The image `nginx:alpine` of Docker Hub runs as the credential
    proxy, which holds the secrets of the upstreams.
  - The image `moby/buildkit:rootless` of Docker Hub runs as the
    builder.
  - The program of the image `docker/buildx-bin:latest` of Docker Hub
    runs in the container of the builder. It writes the tarball that
    `start` loads into Docker, so it decides the names and the contents
    of the images that the load adds.
  - The image `alpine:3` of Docker Hub and its packages run in the
    container that loads the egress limits, as root with the capability
    `NET_ADMIN`, and in the sidecars.
  - The image `alpine:3` of Docker Hub and its package `squid` run as
    the proxy of the app gateway.
  - The tools that the features install in the image of the workspace,
    such as VS Code and Claude Code, run in the box.

  ["Releases"](#releases) states why normalbox does not pin a release.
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
    ["Risk of a window of the app that stays open"](supervisor.md#risk-of-a-window-of-the-app-that-stays-open)
    describes the details.
- A later container uses what a program in the box wrote to a resource
  that stays after the container is removed. So an attacker who
  controlled a program in the box can keep that control after the
  container is created again. The following are 2 examples:
  - An extension of VS Code in a volume runs in the later container.
  - A Service Worker in the Chrome profile answers the requests of the
    pages of the app in place of the app. So it can change a page, and
    the changed page can use the app as the user does, for example to
    run a program in the later container.

  normalbox does not check what these resources hold, and no command of
  normalbox removes all of them.
  ["Persisted resources"](#persisted-resources) lists these resources.

## Persisted resources

The following resources stay even after the container is removed:

- The image of the workspace, and the volume of the builder, which
  holds the layers and the cache mounts of the builds.
- The volumes of the features. A volume keeps only what must stay when
  the container is created again, such as `~/.claude`, `~/.ssh`, and the
  servers and the extensions that VS Code downloads.
- The Chrome profile of the workspace, which holds the data that the
  pages of the app save, such as Service Workers, the HTTP cache and
  IndexedDB.
- The paths of the host that the box mounts and can write, such as the
  directory of the workspace.
  ["Paths that the box can write"](trust.md#paths-that-the-box-can-write)
  states them.
- The data of the DinD of the workspace, when the setup of the host
  keeps them.

A program in the box can write each of these resources. It writes the
image and the volume of the builder through the Dockerfile.
["Accepted risks"](#accepted-risks) states the risk that follows.

## Alternatives not taken

### Containers and grants

- **A compose file of the workspace.** A rootful daemon mounts any path
  of the host that a compose file names.
- **A name of a workspace from the name of its directory.** An attacker
  could create a directory with the name of another workspace elsewhere
  and receive its grants, such as its upstreams, its DinD and its
  directory in `projects/`.
- **A cleanup that asks the DinD to stop its containers.** A program in
  the box can start a privileged container on the DinD, so the answer of
  the DinD does not show that its containers have stopped. The host
  stops the DinD itself.
- **Syntax of substitution in a string of `env`.** A generated value is
  a mapping, such as `{from: proxy_token}`, so no value needs an escape.
- **The names of the variables of the proxy token in `trust.yaml`.**
  `config.yaml` can give the proxy token to a variable of any name, such
  as `GITLAB_TOKEN`. The credential proxy relays the token only to the
  upstreams that `trust.yaml` grants, so the name of the variable does
  not change what the token reaches.
- **Checks of the settings of the features in the code that reads
  `trust.yaml`.** Each feature checks its own settings, such as the
  types of the values, because only the feature knows what the file that
  it writes accepts. For example, the feature `git` checks the values
  that it writes to `/etc/gitconfig`.
- **A volume for the home directory.** The volume would have the
  following effects:
  - Docker copies the content of the image into a named volume only when
    the volume is empty. So what the Dockerfile puts in the home
    directory, such as rustup, would stay as it was when the volume was
    created.
  - A change that a program in the box makes in the home directory would
    stay after the container is created again.

### Cleanup

- **Reading `config.yaml` in the cleanup to find the features to clean
  up.** A program in the box can change `config.yaml` during the run. So the run
  records its features in the state directory of the workspace at its
  start, and the cleanup reads that record.
- **A record of the values of `trust.yaml` at the start of a run, for
  the cleanup of what the run left.** ["Cleanup"](supervisor.md#cleanup)
  states which `trust.yaml` each cleanup reads. Such a record would need
  to replay all features and their settings in the global scope, but
  only each feature knows the form of its settings.

### Builds

- **A build on the daemon of Docker.** A program in the box can write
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
- **Docker Buildx on the host.** ["Buildx"](builder.md#buildx) states
  what a registry of the Dockerfile can make the client of BuildKit do.
- **The variable `BUILDKIT_NO_CLIENT_TOKEN` for a Buildx on the host.**
  With the variable, BuildKit requests the token itself, in the
  container of the builder. BuildKit then asks the client for the
  credentials themselves in place of a token (`AddResponses` in
  `util/resolver/authorizer.go` of BuildKit v0.35.1). So the variable is
  safe only while the client finds no credentials of the user, and a
  later release of Buildx can add a place where it finds them. The
  documents of BuildKit v0.35.1 and of Buildx v0.39.1 do not state the
  variable.
- **A container of the builder that stays while the workspace runs.** No
  program uses the container between 2 builds.
- **The `docker-container` driver of Docker Buildx.** The driver starts
  BuildKit in a privileged container (`driver/docker-container/driver.go`
  of Buildx v0.39.1). normalbox starts the container itself, so that the
  container gets the capabilities and the seccomp profile that
  ["The container"](builder.md#the-container) states.
- **`--no-cache` for `--rebuild`.** The volume of the builder holds the
  cache mounts as well as the layer cache, and a step of 1 build can
  write a cache mount that a later build reads. `--rebuild` removes the
  whole volume, so it does not depend on which parts of the volume
  `--no-cache` makes a build ignore.

### Releases

- **Pinned releases of the programs and the images that a run uses.**
  Examples are VS Code and nginx. A pinned release does not receive the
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
- **A setting of a feature that selects the release of its tool.** The
  image decides the releases of the tools, in the same way as it decides
  the releases of the packages of apt. A build of the image updates
  them.
- **Stopping a tool in the box from updating itself.** The user decides
  whether to stop such updates.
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
- **The socket of the ssh-agent in the box.** A client of the agent can
  do more than the programs in the box need, so the box gets the socket
  of [a filter](features/ssh.md#the-filter).
- **`ssh-add -h`.** The keys in the agent are already limited to the
  hosts that the programs in the box may use.

### The network of the box

- **An internal network of Docker for the box.** Such a network has no
  route to a public address either, and the programs in the box need
  public sites, such as package registries.
- **The capability `NET_RAW` for the box.**
  ["The rules of the box"](egress.md#the-rules-of-the-box) and
  ["The rules of the builder"](egress.md#the-rules-of-the-builder) state
  why the box runs without it.
- **Rules in the network namespace of the host.** They need root on the
  host, and the user who runs normalbox needs only the access to Docker.
- **An exception in the rules for the DNS servers that the embedded DNS
  server of Docker forwards to.** ["Names"](egress.md#names) cites pages of
  the Docker documentation, and the cited pages do not state where a
  container shows these servers. The same section states when the rules
  reject the lookups.

### The app

- **A published port of Docker for the app.** The app would be a port
  of `127.0.0.1` of the host, with the consequences that
  ["Accepted risks"](#accepted-risks) lists for a forwarded port. The
  port of the app would exist during each run, but a forwarded port
  exists only when the user creates it.
- **A link hook that refuses the URLs of the loopback interface.** The
  hook does not see a redirect in the default browser. An attacker can
  give the hook the URL of a public site, and that site can redirect the
  browser to a port of `127.0.0.1`.
- **A sidecar for the connections of the window to the app.** A sidecar
  carries 1 connection, so this way starts 1 container for each
  connection of the window. 1 load of the workbench of VS Code 1.149.1
  made about 100 connections to the app, so that load would start about
  100 containers.
- **Removing the challenges of the schemes `Negotiate` and `NTLM` from
  the responses in the app gateway.** The gateway reads only the
  responses to the requests with an `http` URL. The WebSockets of the
  app use a tunnel to the app, and the gateway does not read the bytes
  of a tunnel. So the gateway cannot remove a challenge that the app
  sends in the handshake of a WebSocket. The source of Chromium at the
  commit that ["Accepted risks"](#accepted-risks) names shows the
  following, and it was read and not run:
  - The handshake of a WebSocket accepts a response with the status 401
    for the authentication
    (`net/websockets/websocket_basic_handshake_stream.cc`).
  - The same transaction handles an ordinary request and the handshake
    of a WebSocket, and it handles the challenge of each response
    (`ForWebSocketHandshake` and `HandleAuthChallenge` in
    `net/http/http_network_transaction.cc`).

  By this reading, Chrome treats a challenge in the handshake in the
  same way as the challenge of an ordinary request. Then the conditions
  that ["Accepted risks"](#accepted-risks) states for a challenge from a
  server also decide whether Chrome answers a challenge in the
  handshake, and the removal would not stop an attacker.
- **A proxy that normalbox implements in the supervisor on `http.client`
  of CPython, in place of Squid.** The proxy must forward only a head
  that Chrome reads in the same way as the proxy.
  ["The responses that the gateway refuses"](app-gateway.md#the-responses-that-the-gateway-refuses)
  states why. `http.client` is made for a client, and it does not read
  a head in the same way as Chrome. For example, it ends the status line
  only at a line feed (`HTTPResponse._read_status` in
  `Lib/http/client.py` of CPython 3.13.5), and Chrome ends it also at a
  carriage return (`FindStatusLineEnd` in `net/http/http_util.cc` of
  Chromium 158.0.8127.107). So normalbox would have to write and
  maintain a check for each such difference.
- **Changes to the files of the Chrome profile.** An example is
  `Preferences`. Chrome manages these files, and their form can change between
  releases.
- **The settings of the workspace (`.vscode/settings.json`) for the
  defaults of the extension that normalbox installs in VS Code.**
  ["The harness"](features/vscode.md#the-harness) describes the
  extension. The
  settings of the workspace override the user settings, and the user
  could not change them back.

### Links

- **An extension of Chrome for the link hook.** Branded Chrome 137 and
  later has no `--load-extension` ("PSA: Removing `--load-extension`
  flag in Chrome branded builds",
  https://groups.google.com/a/chromium.org/g/chromium-extensions/c/1-g8EFx2BBY).
- **The port of remote debugging for the link hook.** The box can reach
  the port.
- **Handling the links of VS Code inside VS Code.** An example is to
  handle them in the extension that normalbox installs in VS Code. VS
  Code runs in the box, so a program in the box can change how VS Code
  opens a link.
- **`docker exec` for the relay of a callback.** `docker exec` runs a
  program from the files of the box, in every namespace of the box, so
  a program in the box can replace the program. A sidecar runs a
  program from the files of the `normalbox-sidecar` image, and joins only
  the network namespace of the box.
- **A published port of Docker for the relay of a callback.** Docker
  sends the connections of a published port to the address of `eth0` of
  the box. The program in the box that receives a callback listens on
  `127.0.0.1`, so it does not receive these connections.
- **A direct call of `rundll32.exe url.dll,FileProtocolHandler` in
  WSL, in place of `xdg-open`.** It ignores the setting that the user
  gave to `xdg-open`.
- **Percent-encoding the characters of a URL before `xdg-open` receives
  it.** It changes a string that the hook does not own, and a server
  can treat `%28` and `(` as different. It also does not remove `&` and
  `%`, which `cmd.exe` interprets.
- **Refusing a URL that does not pass a check of its characters.** A
  check of validity is not enough, because
  `https://example.com/$(Get-Date)` is a valid URL. A check that also
  refuses `$` does not remove `&`, which `cmd.exe` interprets.
- **A port of the supervisor that redirects to the URL, so that
  `xdg-open` receives only a URL that normalbox made.** It adds a
  listener to the supervisor, and a host that meets
  [the requirements of `xdg-open`](xdg-open.md) does not need it.
- **A command that checks `xdg-open`.** The written procedure in
  [xdg-open.md](xdg-open.md) is enough.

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

### Commands

- **The configuration that the user keeps for the Docker client.** The
  client gives some settings of that configuration to each container
  that it creates. For example, it sets the `proxies` as environment
  variables of the container, and such a setting can hold a password. A
  program in the box can read the environment of the box.
  ["The configuration of the Docker client"](commands.md#the-configuration-of-the-docker-client)
  states what normalbox uses in place of that configuration.
- **A container that sets each proxy variable itself.** The reference of
  the Docker CLI v29.10.2 calls each setting of `proxies` the default
  value of its variables ("Automatic proxy configuration for containers"
  in `docs/reference/commandline/docker.md`). But a later release of
  Docker can add a setting that normalbox does not set, and that setting
  would reach the box.
- **The plain mode of the progress of Docker, with all control sequences
  removed.** The user would lose the progress display of a terminal.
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
