# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and this project follows [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- `validate` action: kubeconform schema checks and offline Flux Kustomization builds.
- `smoke-render` action: offline HelmRelease and recursive Flux renders.
- `flate-diff` action: rendered pull request diff with a Markdown comment.
- `cluster-diff` action: live cluster diff and capacity report through the caller's kubeconfig.
- `assert-write-denied` action: probe that an admission policy denies a real write.
- CI with unit, golden, fixture and kind integration tests.

### Changed

- Read the API server address from the kubeconfig.
- Replace the three access-hint inputs with one optional `rbac-hint`.

### Fixed

- Verify yq downloads and centralize pinned tool checksums.
- Track tool defaults in Renovate and group Flate and Flux updates with their action pins.
- Explain how to clear field ownership after an accepted write probe.
