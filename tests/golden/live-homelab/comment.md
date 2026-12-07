| Action | Kind | Namespace/Name | Owner |
| --- | --- | --- | --- |
| 🟢 | Namespace | demo | unknown |
| 🟡 | ConfigMap | apps/notes | Kustomization/flux-system/components |
| 🟡 | Deployment | apps/api | Kustomization/flux-system/components |
| 🟡 | Deployment | jellyfin/jellyfin | HelmRelease/jellyfin/jellyfin |
| 🔴 | Service | apps/old | Kustomization/flux-system/components |

⚠️ **Will restart (1):** `jellyfin/jellyfin`

Capacity and fit could not be computed because the CI identity could not list nodes and pods (Forbidden). Apply the ci-cluster-diff ClusterRole for group tag:ci-homelab, with get/list on nodes, pods, persistentvolumes and csistoragecapacities. This pull request adds that RBAC, so this check fails until the change is merged and Flux has applied it.

[Workflow run](https://example.test/run/1)
