# Changelog

## 0.1.3 - Unreleased

### Added
- The type `cncf-distribution` of an upstream, with which a program in the
  box can push and pull images of a registry of container images without
  the secret of the registry.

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
