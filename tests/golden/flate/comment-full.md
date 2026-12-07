## Flate rendered diff

Base `631a3fff0918365b1686e7d04ec038780fa2ca27` · head `3ceeca4fb44d7e052b1382968f74d2410c3124db` · Kubernetes `1.34.8` · flate `0.8.2`

Secrets are excluded. Missing Secret inputs are tolerated, so SOPS decryption is not required. Checksum annotations and Helm chart metadata are omitted.

**0 added / 3 changed / 0 removed**

| | Kind | Namespace/Name | Owner | What changed |
| --- | --- | --- | --- | --- |
| 🟡 changed | HelmRelease | `monitoring/kube-prometheus-stack` | Kustomization flux-system/components | chart version |
| 🟡 changed | Job | `monitoring/kube-prometheus-stack-admission-create` | HelmRelease monitoring/kube-prometheus-stack | create image |
| 🟡 changed | Job | `monitoring/kube-prometheus-stack-admission-patch` | HelmRelease monitoring/kube-prometheus-stack | patch image |


### Kustomization flux-system/components
<details>
<summary>🟡 changed HelmRelease monitoring/kube-prometheus-stack</summary>

chart version:
- 94.4.1
+ 94.5.0

</details>

### HelmRelease monitoring/kube-prometheus-stack
<details>
<summary>🟡 changed Job monitoring/kube-prometheus-stack-admission-create</summary>

create image:
- "ghcr.io/jkroepke/kube-webhook-certgen:1.11.1"
+ "ghcr.io/jkroepke/kube-webhook-certgen:1.11.2"

</details>
<details>
<summary>🟡 changed Job monitoring/kube-prometheus-stack-admission-patch</summary>

patch image:
- "ghcr.io/jkroepke/kube-webhook-certgen:1.11.1"
+ "ghcr.io/jkroepke/kube-webhook-certgen:1.11.2"

</details>
