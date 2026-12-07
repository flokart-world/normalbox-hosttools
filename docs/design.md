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
- The containers run without privileges on the rootful Docker Engine of
  the host. The daemon does not grant the entitlement
  `security.insecure` of BuildKit, so a build of a workspace cannot run
  a privileged step.
- The host runs systemd with the user manager.
- The app runs in the box, and the user operates it in a window of
  Chrome in app mode.

### What normalbox does not protect

- A vulnerability of the kernel.
- A vulnerability of the browser, because the browser is the last
  boundary.
- Data that leaves through a granted upstream or a granted site.
- What the user handles in the app, such as an open file or a secret
  that the user types in the terminal. An attacker can see it.
- What the user takes out of the browser, such as a downloaded file or
  the clipboard.
- A link of an external scheme that the user allows in the dialog of
  Chrome.

## Accepted risks

- A program in the terminal of the box can write any text to the
  clipboard of the host with OSC 52, just after the user presses a key
  or a button of the mouse. If the user pastes that text into a
  terminal of the host, the text can run there. The box still cannot read
  the clipboard.
- A page that the box changed can open 1 URL of its choice in the default
  browser for each action of the user. normalbox does not show the URL
  for a check.
- A page can open 1 link of an external scheme, such as mailto, without
  an action of the user.
- While a relay of a callback runs, any program or page on the host can
  reach the program in the box that listens on the port.
- A page of a forwarded port can read the cookies of the other ports of
  `127.0.0.1` in the default browser. The user opens such a port
  explicitly.
- An attacker can do on a Git hosting service, such as GitLab, whatever
  the keys in the ssh-agent that the flavor names allow. Put in the agent
  only the keys of the services that the programs in the box may use.
- The harness (the extension that normalbox installs in the VS Code
  of each box) requires VS Code 1.93 or later, but the first release that
  accepts the removal of a key binding with a command that starts with
  `-` is not known. On a release of 1.93 or later that does not accept
  the removal, the paste keys of the terminal stay bound, and nothing
  reports it.
- The harness can miss the output that arrives at the same time as the
  start of a command. Claude Code copies text after an action of the
  user, and that action comes after the start of Claude Code.
- When Chrome is a child process of the supervisor, nothing ends Chrome
  when the supervisor is killed.
- The cleanup after a stop of the host without `stop` is best effort. A
  logout stops the workspace, because normalbox does not enable
  lingering.

## Images and volumes

- The image decides the releases of the tools, in the same way as it
  decides the releases of the packages of apt. A build of the image
  updates them. So the feature `claude` has no build arg that selects the
  release of Claude Code.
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
- normalbox does not stop the updates of Claude Code, because the
  user decides whether to stop them.

## Alternatives not taken

### Containers and grants

- A compose file of the workspace. A rootful daemon mounts any path of
  the host that a compose file names.
- A name of a workspace from the name of its directory. An attacker could
  create a directory with the name of another workspace elsewhere and
  receive its grants, such as its upstreams, its dind and its directory in
  `projects/`.
- A grant of dind to each workspace in `trust.yaml`. The user who starts
  the dind of a workspace in `configurations.dind.root` grants dind
  already.
- Syntax of substitution in a string of `env`. A generated value is a
  mapping, such as `{from: proxy_token}`, so no value needs an escape.
- Names of variables in `trust.yaml`. The proxy relays only to the
  granted upstreams, so the name of the variable that holds the proxy
  token does not change what the token reaches.
- Checks of the form of a value in the reader of `trust.yaml`. The part
  that writes a value into a configuration decides what the configuration
  accepts, so the part that writes the value checks the form.

### Cleanup

- The features to clean up from `config.yaml`. An attacker can change
  `config.yaml` during the run, so the cleanup uses the record of the
  features that the run writes at its start.
- A skip of the steps of dind when the socket of the dind is missing. An
  attacker can remove the socket from the box or through its own dind, so
  a missing socket does not show that the dind has stopped.
- A record of the values of `trust.yaml` at the start of a run, for the
  cleanup of what the run left. [commands.md](commands.md) states which
  `trust.yaml` each cleanup reads. A record of the values would need a
  way to record the settings of every feature in the global scope, and
  only each feature knows the form of its settings.

### Releases

- Pinned releases of VS Code and of nginx. A pinned release does not
  receive the fixes of vulnerabilities.
- A minimum age of the releases that a run uses, so that a malicious
  release is withdrawn before a run uses it. It would not work for the
  following reasons:
  - The update service of VS Code gives the time of the build, not the
    time of the release. On 2026-12-06, 1.145.3 was released 3.7 days
    after its build, so a minimum age of 3 days would not delay it.
  - It is not known whether a withdrawn release leaves the list of the
    update service.
  - Docker Hub gives only the current image of a tag, so the tools would
    have to keep the images that the runs saw. The delay would then
    depend on how often runs start.
  - The extensions, Claude Code and the image of the sidecar would still
    have no minimum age.
- A mode that works offline. Most of the work in a box needs the
  network.
- The commit of VS Code in the environment that Compose sets. The CLI
  and the server must take their release from the same value, which is
  the `ENV` of the image.

### Secrets

- The secrets of Compose, because of the following reasons:
  - A secret from a file is a bind mount, and the container sees the
    owner and the mode of the file on the host. So a worker of nginx
    that does not run as the owner cannot read a file with mode 0600.
  - A secret from an environment variable is a file in the writable
    layer of the container. The copy stays on the disk until the
    container is removed.
- A shared `~/.claude` that every workspace can write. A workspace that
  writes `CLAUDE.md`, the transcripts of another workspace or
  `.gitconfig` can give instructions to the AI of another workspace, or
  run code in git of another workspace with `core.hooksPath` or
  `core.fsmonitor`.
- `ssh-add -h`. The keys in the agent are already limited to the hosts
  that the programs in the box may use.

### The app

- A language other than English for the UI. A language pack can fail to
  match the release of the server.
- Changes to the files of the Chrome profile, such as `Preferences`.
  Chrome manages these files, and their form can change between releases.
- 2 extensions in place of the harness. They would need 2 of each of the
  following: the VSIX, the install step, the report of a failure, the
  tests and the reason of `engines.vscode`.
- An image that builds the VSIX. The host tools pack the VSIX with the
  standard library of Python, so the build needs no other tool or release.
- A VSIX in the repository. A VSIX cannot be reviewed.
- The settings of the workspace (`.vscode/settings.json`) for the
  defaults of the harness. They override the user settings, and the
  user could not change them back.
- A step in the container that writes `"copyOnSelect": false` at each
  start of the container. It would overwrite the choice of the user,
  or would need a tool that edits JSON in the image of the workspace.

### Links

- An extension of Chrome for the link hook. Branded Chrome 137 and later
  has no `--load-extension`.
- The port of remote debugging for the link hook. The box can reach the
  port.
- The opener of VS Code for its links. The box can change
  it.
- Giving the URL to `xdg-open` when a page of the app navigates to
  another site. A page can change `location.href` many times without an
  action of the user.
- `docker exec` for the relay of a callback. It enters every namespace
  of the box.
- A published port of Docker for the relay of a callback. It reaches only
  `eth0` of the box, and a callback listens on `127.0.0.1`.

### Forwards of ports

- A forward that runs in the foreground. The benefit of such a forward is
  that it closes when the user stops the command. A forward stays open
  while the workspace is in use, so this benefit does not apply. Such a
  forward also gives no way to delete or to list the forwards.
- A column of the state of the relay in the list. While the workspace
  runs, a relay stops only on a failure, and the warning of each
  connection reports the failure.
- Monitoring of the sidecars. When the box stops, the workspace stops.
  When only a sidecar ends, the warning of each connection tells the
  user, and the user deletes the forward with `-d` and then creates it
  again with `-c`.
- Exit status 3 of `forward` for a workspace that does not run. Exit
  status 3 of `status` reports the result of a query, and not the failure
  of an operation.
- A summary of the warnings in the reply of `forward`. `status` and the
  log show them.
- A sidecar that waits with a finite `sleep` or with `tail -f /dev/null`.
  POSIX.1-2024 requires `sleep` to accept values up to 2147483647 seconds
  (the RATIONALE of `sleep`), and leaves it unspecified whether `tail`
  ignores `-f` for a file that is not a FIFO, a pipe or a regular file
  (the option `-f` of `tail`).

### Commands

- A service of the user manager for the supervisor. Its output goes to
  the journal. A parent that follows the log and shows it can show the
  progress of Docker only in the plain mode, and not in the mode for a
  terminal.
- `systemd-run` with `--pipe` or `--pty`. `systemd-run` waits until the
  service ends, so `start` cannot return when the workspace is ready.
- An exec into `systemd-run --scope`. After the exec, the process is
  `systemd-run`, so normalbox cannot receive the error when the scope is
  not created, and the user sees only the error text of systemd. The
  lock of the workspace is a lock on an open file description, so the
  exec would also have to pass its file descriptor to the command.
  systemd-run(1) of systemd v257.13 does not state that the command
  inherits the file descriptors.
- The supervisor as a child of `systemd-run --scope`. It receives the
  error, but `start`, which uses a fork and a pipe for the ready state,
  would need a new process and a way to pass its conditions.
- `KillMode=mixed`. systemd.kill(5) defines that this mode sends SIGTERM
  to the main process, and a scope has no main process. So no process
  receives SIGTERM, and every process receives SIGKILL.
