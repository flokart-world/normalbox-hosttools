# Changelog

## 0.1.2 - Unreleased

### Added
- The key `shm_size` of a flavor in `trust.yaml`, which sets the size of
  `/dev/shm` of the box.
- The type `custom` of an upstream, which adds the secret in a header
  whose name the key `header` sets.
- The key `read_only` of an upstream, which makes the proxy relay only the
  methods `GET` and `HEAD`.
- `from: {proxy_token: <name>}` in `env` of `config.yaml`, which gives a
  token of the credential proxy that only the upstream `<name>` accepts.

## 0.1.1 - 2026-12-19

### Added
- The feature `gpu`, which gives the box the devices of CDI that the host
  names in `trust.yaml`, such as the GPUs of NVIDIA.

## 0.1.0 - 2026-12-19

### Added
- Initial release.
