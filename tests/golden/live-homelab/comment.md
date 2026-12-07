| Action | Kind | Namespace/Name | Owner |
| --- | --- | --- | --- |
| 🟢 | Namespace | demo | unknown |
| 🟡 | ConfigMap | apps/notes | Kustomization/flux-system/components |
| 🟡 | Deployment | apps/api | Kustomization/flux-system/components |
| 🟡 | Deployment | jellyfin/jellyfin | HelmRelease/jellyfin/jellyfin |
| 🔴 | Service | apps/old | Kustomization/flux-system/components |

⚠️ **Will restart (1):** `jellyfin/jellyfin`

Capacity and fit could not be computed because the CI identity could not list nodes and pods (Forbidden). Grant the CI identity read access to nodes, pods, persistentvolumes and csistoragecapacities. Flux must reconcile ClusterRoleBinding ci-cluster-diff for group tag:ci-homelab. If a tailscale.com/cap/kubernetes grant sets impersonated groups for this tag, those groups replace the tag and must include tag:ci-homelab.

[Workflow run](https://example.test/run/1)
