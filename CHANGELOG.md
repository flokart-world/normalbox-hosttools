# Changelog

## 0.1.4 - 2026-12-21

### Changed
- The image of a workspace must contain bash 5.1 or later. The feature
  `vscode` reports a problem when the bash of the image is older.

### Fixed
- The message that VS Code exited before its server was downloaded
  reaches the output of the container and `start.log`. The container
  could stop before the message was written.

## 0.1.3 - 2026-12-21

### Added
- The type `cncf-distribution` of an upstream, with which a program in the
  box can push and pull images of a registry of container images without
  the secret of the registry.
- The build arg and the environment variable `NORMALBOX_WORKSPACE_DIR`,
  which give the Dockerfile of the workspace and the container the path
  of the workspace in the container.

### Changed
- The names of the build args that start with `NORMALBOX_` are reserved
  for normalbox. A Dockerfile that already declares
  `NORMALBOX_WORKSPACE_DIR` for another use now gets the path of the
  workspace in place of its default value.

### Fixed
- The credential proxy rejects a secret that ends with an extra newline
  when the file changes after the start, as the check at the start does.

## 0.1.2 - 2026-12-20

### Added
- The key `shm_size` of a flavor in `trust.yaml`, which sets the size of
  `/dev/shm` of the box.
- The type `custom` of an upstream, which adds the secret in a header
  whose name the key `header` sets.
- The key `read_only` of an upstream, which makes the proxy relay only the
  methods `GET` and `HEAD`.
- `from: {proxy_token: <name>}` in `env` of `config.yaml`, which gives a
  token of the credential proxy that only the upstream `<name>` accepts.
- The value `intercept` of the key `access` of an upstream, with which the
  box sends a request to the URL of the service over TLS. The box gets the
  certificate of a CA that normalbox creates at each start, and must trust
  it.

### Changed
- A `url` of an upstream in a form other than `https://<host>` or
  `https://<host>:<port>` stops each command that reads `trust.yaml`, and
  not only a run that requests the upstream.

## 0.1.1 - 2026-12-19

### Added
- The feature `gpu`, which gives the box the devices of CDI that the host
  names in `trust.yaml`, such as the GPUs of NVIDIA.

## 0.1.0 - 2026-12-19

### Added
- Initial release.
