# Changelog

## [0.1.0] - Unreleased

### Added
- `bin/normalbox` runs a workspace in a box, which is 1 container for the
  programs of the workspace and an app. `start`, `stop`, `restart`,
  `open` and `status` control the run of a workspace. `forward` forwards
  ports of the box to the host.
- The app opens in a window of Chrome with a profile for each workspace.
  The link hook opens the sites outside the app in the default browser of
  the user, and relays the callback of a sign-in to the box.
- `trust.yaml` on the host registers the workspaces and holds the settings
  that a workspace cannot change. A flavor selects the app and the
  features of the workspaces that use it.
- The proxy adds the secret of an upstream, such as GitLab, to the
  requests from the box, so the box gets only a token for the proxy.
- The feature `vscode` runs VS Code as the app. The feature `claude` adds
  Claude Code. The feature `dind` gives the box the Docker daemon that the
  host runs for the workspace. The feature `git` gives the system
  configuration of git. The feature `ssh` gives the box the ssh-agent
  that the flavor chooses.
- The tools run on Linux and on WSL2. On WSL2, the window opens in Chrome
  of Windows.
