# Flux CI actions

Composite GitHub Actions for reviewing Flux changes on Linux runners.

- [`validate`](#validate) checks Kubernetes schemas and builds Flux Kustomizations offline.
- [`smoke-render`](#smoke-render) renders HelmReleases and recursive Flux builds offline.
- [`flate-diff`](#flate-diff) compares rendered pull request changes and writes a comment and full diff.
- [`cluster-diff`](#cluster-diff) compares rendered manifests against a live cluster and estimates capacity.
- [`assert-write-denied`](#assert-write-denied) verifies that an admission policy denies a real write.

## Versions

Pin to a release commit and keep the version in a comment so Renovate can
update the pin. For example, use
`iuriaranda/flux-ci-actions/validate@<sha> # v0.1.0` with the release SHA.
`@v0` tracks the major release tag when available.

## Authentication and permissions

Offline jobs need `contents: read` for checkout. Public schema and chart
downloads need runner network access. For `flate-diff`, check out with
`fetch-depth: 0` and retain read access to `origin` for its explicit base fetch.
On events other than `pull_request`, supply `base-sha` and `head-sha`.

The caller establishes live cluster connectivity and authentication before
invoking either live action. They use `KUBECONFIG` or `~/.kube/config` and
honor the optional `context` input. The `api-server` input is display text.
Use a dedicated CI identity with read access to rendered objects, Flux
inventory and capacity inputs. Kubernetes authorizes server-side dry-run
as a write, so grant the necessary create, update and patch verbs and use
an admission policy to deny persistence for that identity. The write probe
targets an existing ConfigMap and attempts to remove its probe annotation
if admission unexpectedly accepts the write. Run it only with the intended
CI identity and policy.

Grant `id-token: write` to a live job if the caller's login uses OIDC.
Grant `pull-requests: write` to jobs that post PR comments.
Fork PRs can run offline checks with a read token. Skip live jobs and
sticky comment jobs on fork PRs, which do not have the required access.

## Examples

### Offline PR diff with a sticky comment

```yaml
name: Rendered diff
on: pull_request
permissions:
  contents: read

jobs:
  render:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0
      - uses: iuriaranda/flux-ci-actions/flate-diff@<sha> # v0.1.0
      - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        if: always()
        with:
          name: flate-diff
          path: ${{ runner.temp }}/flate/

  comment:
    needs: render
    if: >-
      always() &&
      github.event.pull_request.head.repo.full_name == github.repository &&
      (needs.render.result == 'success' || needs.render.result == 'failure')
    runs-on: ubuntu-latest
    permissions:
      pull-requests: write
    steps:
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          name: flate-diff
      - uses: marocchino/sticky-pull-request-comment@5770ad5eb8f42dd2c4f34da00c94c5381e49af88 # v3.0.5
        with:
          header: flate-rendered-diff
          path: comment.md
```

### Live diff with Tailscale OIDC

Configure the Tailnet trust policy, the CI tag and Kubernetes permissions
for the resulting identity. Store the OAuth client ID, audience, and API
proxy URL as Actions variables in the caller repository.

```yaml
name: Live cluster diff
on: pull_request
permissions:
  contents: read

jobs:
  live:
    if: github.event.pull_request.head.repo.full_name == github.repository
    runs-on: ubuntu-latest
    permissions:
      contents: read
      id-token: write
      pull-requests: write
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: tailscale/github-action@064b10558093f38325e838ddea35486bdc6b1d5c # v4.4.0
        with:
          oauth-client-id: ${{ vars.TS_OAUTH_CLIENT_ID }}
          audience: ${{ vars.TS_AUDIENCE }}
          tags: tag:ci
      - name: Configure kubeconfig
        env:
          API_SERVER: ${{ vars.KUBERNETES_API_PROXY }}
        run: tailscale configure kubeconfig "$API_SERVER"
      - uses: iuriaranda/flux-ci-actions/assert-write-denied@<sha> # v0.1.0
      - uses: iuriaranda/flux-ci-actions/cluster-diff@<sha> # v0.1.0
        id: diff
        with:
          api-server: ${{ vars.KUBERNETES_API_PROXY }}
      - uses: marocchino/sticky-pull-request-comment@5770ad5eb8f42dd2c4f34da00c94c5381e49af88 # v3.0.5
        if: always() && steps.diff.outputs.comment-path != ''
        with:
          header: live-cluster-diff
          path: ${{ steps.diff.outputs.comment-path }}
```

### Live diff with a kubeconfig secret

The runner must already be able to reach the API server. Use a kubeconfig
issued for the dedicated CI identity with access to the desired context.

```yaml
name: Live cluster diff
on: pull_request
permissions:
  contents: read

jobs:
  live:
    if: github.event.pull_request.head.repo.full_name == github.repository
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - name: Configure kubeconfig
        env:
          CI_KUBECONFIG: ${{ secrets.CI_KUBECONFIG }}
        run: |
          umask 077
          printf '%s\n' "$CI_KUBECONFIG" > "$RUNNER_TEMP/ci-kubeconfig"
          printf 'KUBECONFIG=%s/ci-kubeconfig\n' "$RUNNER_TEMP" >> "$GITHUB_ENV"
      - uses: iuriaranda/flux-ci-actions/assert-write-denied@<sha> # v0.1.0
        with:
          context: ci
      - uses: iuriaranda/flux-ci-actions/cluster-diff@<sha> # v0.1.0
        with:
          context: ci
      - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        if: always()
        with:
          name: live-cluster-diff
          path: |
            cluster-diff-comment.md
            cluster-diff-out/comment-full.md
```

## Action reference

Inputs are strings. Use `"true"` or `"false"` for boolean settings. When
provided, `root`, `path`, and relative output paths resolve from the caller's
workspace. `flux-path` and `kustomization-file` resolve from `root`.

### `validate`

Validate Kubernetes schemas and build Flux Kustomizations offline.

| Input | Default | Purpose |
| --- | --- | --- |
| `path` | `kubernetes/` | Manifest file or directory to validate |
| `kubernetes-version` | `1.31.0` | Kubernetes schema version |
| `schema-locations` | See schema locations below | One kubeconform schema location per line |
| `kubeconform-args` | `-ignore-missing-schemas -summary -verbose` | Whitespace-separated kubeconform arguments |
| `kubeconform-version` | `0.8.0` | Kubeconform CLI release |
| `flux-version` | `2.10.1` | Flux CLI release |
| `yq-version` | `v4.44.3` | Mike Farah yq CLI release |
| `run-kubeconform` | `true` | Run schema validation |
| `run-flux-build` | `true` | Build Flux v1 Kustomizations offline |

Default `schema-locations` value.

```text
default
https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json
```

This action has no outputs.

### `flate-diff`

Test and diff rendered manifests against a git base.

| Input | Default | Purpose |
| --- | --- | --- |
| `path` | `./kubernetes` | Path to render |
| `kube-version` | `1.34.8` | Kubernetes version passed to Helm rendering |
| `flate-version` | `0.8.2` | Flate CLI release |
| `base-sha` | `${{ github.event.pull_request.base.sha }}` | Base commit to fetch and render |
| `head-sha` | `${{ github.event.pull_request.head.sha }}` | PR head commit shown in the comment |
| `run-url` | Current workflow run URL | Workflow run URL |
| `output-dir` | empty | Directory for logs, JSON and comments. Falls back to `$RUNNER_TEMP/flate`. |
| `allow-missing-kinds` | `Secret` | Comma-separated kinds allowed as missing inputs |
| `skip-kinds` | `Secret,CustomResourceDefinition` | Comma-separated kinds omitted from the diff |
| `strip-attrs` | See strip attributes below | One attribute to strip per line |
| `comment-title` | `## Flate rendered diff` | Markdown heading for the comment |

Default `strip-attrs` value.

```text
helm.sh/chart
checksum/
checksum.config./
app.kubernetes.io/version
chart
```

| Output | Purpose |
| --- | --- |
| `comment-path` | Path to the sticky comment |
| `full-comment-path` | Path to the full Markdown diff |
| `test-status` | Exit status from flate test |
| `diff-status` | Exit status from flate diff, or 0 when skipped |

### `smoke-render`

Render HelmReleases and recursive Flux builds offline.

| Input | Default | Purpose |
| --- | --- | --- |
| `root` | `.` | GitOps checkout root, relative to the caller workspace |
| `flux-path` | `kubernetes/flux` | Root Kustomization build path relative to root |
| `kustomization-file` | `kubernetes/flux/flux-system/gotk-sync.yaml` | Root Kustomization manifest relative to root |
| `kustomization-name` | `flux-system` | Root Flux Kustomization name |
| `kustomization-namespace` | `flux-system` | Root Flux Kustomization namespace |
| `source` | `GitRepository/flux-system/flux-system` | Local Flux source in Kind/namespace/name form |
| `kube-version` | `1.34.8` | Kubernetes version passed to Helm rendering |
| `flate-version` | `0.8.2` | Flate CLI release |
| `flux-version` | `2.10.1` | Flux CLI release |
| `require-deployments` | `true` | Require at least one Deployment in Helm output |

This action has no outputs.

### `cluster-diff`

Diff rendered manifests and estimate capacity against a live Kubernetes cluster.

| Input | Default | Purpose |
| --- | --- | --- |
| `root` | `.` | GitOps checkout root, relative to the caller workspace |
| `flux-path` | `kubernetes/flux` | Root Kustomization build path relative to root |
| `kustomization-file` | `kubernetes/flux/flux-system/gotk-sync.yaml` | Root Kustomization manifest relative to root |
| `kustomization-name` | `flux-system` | Root Flux Kustomization name |
| `kustomization-namespace` | `flux-system` | Root Flux Kustomization namespace |
| `source` | `GitRepository/flux-system/flux-system` | Local Flux source in Kind/namespace/name form |
| `kube-version` | `1.34.8` | Kubernetes version passed to Helm rendering |
| `flate-version` | `0.8.2` | Flate CLI release |
| `flux-version` | `2.10.1` | Flux CLI release |
| `context` | Empty | Kubeconfig context. Empty selects the current context |
| `api-server` | Empty | API server label used in messages only |
| `access-hint` | Empty | Override the hint when reading namespaces is forbidden |
| `capacity-access-hint` | Empty | Override the capacity comment when reading nodes or pods is forbidden |
| `claims-access-hint` | Empty | Override the capacity comment when reading PVCs is forbidden |
| `sha` | `${{ github.sha }}` | Commit shown in the full comment |
| `run-url` | Current workflow run URL | Workflow run URL |
| `comment-path` | `cluster-diff-comment.md` | Markdown comment path, relative to the caller workspace unless absolute |
| `output-dir` | `cluster-diff-out` | Artifact directory, relative to the caller workspace unless absolute |
| `fail-on-no-fit` | `false` | Fail if the capacity projection finds workloads cannot fit |
| `debug-keys` | Empty | Comma-separated Kind/namespace/name keys for debug output |

| Output | Purpose |
| --- | --- |
| `comment-path` | Absolute path to the sticky comment |
| `full-comment-path` | Absolute path to the full Markdown diff |
| `output-dir` | Absolute path to the artifact directory |

### `assert-write-denied`

Require a real write probe to be denied by admission.

| Input | Default | Purpose |
| --- | --- | --- |
| `context` | Empty | Kubeconfig context. Empty selects the current context |
| `namespace` | `flux-system` | Namespace containing the probe ConfigMap |
| `configmap` | `kube-root-ca.crt` | Existing ConfigMap used for the probe |
| `denial-marker` | `ci-cluster-diff: dry-run only` | Literal marker expected in the denial response |
| `field-manager` | `ci-cluster-diff-guard` | Field manager used for the write probe |
| `annotation` | `ci.example.com/admission-guard` | Annotation tested by real server-side apply |
| `policy-name` | `ci-cluster-diff-dry-run-only` | Admission policy name shown on unexpected success |
| `rbac-subject` | `the CI identity` | Identity label shown on unexpected success |

This action has no outputs.

## Comment fixtures

The live homelab golden files are reproduced from the original
`scripts/ci/cluster_diff.py` comment command and homelab's resource and
capacity denial fixture. The flate golden files are reproduced by the
original `.github/scripts/flate_comment.py` from the PR 186 artifact and
compared with both archived Markdown files. That flate fixture also
represents the generic defaults. The live generic outputs show the default
API and capacity wording.

## Bumping tool versions

Renovate updates the action input defaults and groups Flate and Flux version
bumps with their corresponding action SHA updates. When bumping an installer
version that uses pinned checksums, update both Linux architecture hashes in
`scripts/checksums.txt` in the same PR. Renovate cannot compute the hashes.

The installer uses the release's published checksums when there is no matching
tool, version, and architecture entry. The CI integration job catches a pinned
checksum mismatch when it installs a version with a matching entry. A missing
entry uses the published checksum and does not itself fail CI.
