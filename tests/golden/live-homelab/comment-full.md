## Live cluster diff

Merge commit `abc123` compared with the live cluster at `https://homelab.example.ts.net`.

**1 created / 3 changed / 1 deleted, 1 workloads will roll**

| | Kind | Namespace/Name | Owner | WILL ROLL | Changes |
| --- | --- | --- | --- | --- | --- |
| 🟢 | Namespace | demo | unknown |  | created |
| 🟡 | ConfigMap | apps/notes | Kustomization/flux-system/components |  | data.message |
| 🟡 | Deployment | apps/api | Kustomization/flux-system/components | no | spec.replicas |
| 🟡 | Deployment | jellyfin/jellyfin | HelmRelease/jellyfin/jellyfin | WILL ROLL | spec.template.spec.containers[jellyfin].image, checksum annotation |
| 🔴 | Service | apps/old | Kustomization/flux-system/components |  | deleted |

Secrets omitted: 0. RBAC objects omitted: 0 (server-side dry-run of those kinds needs escalate and bind). Admission policy objects omitted: 0.

[Workflow run](https://example.test/run/1)
<details>
<summary>🟢 Namespace demo</summary>

```diff
--- a/Namespace/demo
+++ b/Namespace/demo
@@ -0,0 +1,4 @@
+apiVersion: v1
+kind: Namespace
+metadata:
+  name: demo
```

</details>
<details>
<summary>🟡 ConfigMap apps/notes</summary>

```diff
--- a/ConfigMap/apps/notes
+++ b/ConfigMap/apps/notes
@@ -1,6 +1,6 @@
 apiVersion: v1
 data:
-  message: old
+  message: new
 kind: ConfigMap
 metadata:
   name: notes
```

</details>
<details>
<summary>🟡 Deployment apps/api</summary>

```diff
--- a/Deployment/apps/api
+++ b/Deployment/apps/api
@@ -7,7 +7,7 @@
   name: api
   namespace: apps
 spec:
-  replicas: 1
+  replicas: 2
   template:
     metadata:
       labels:
```

</details>
<details>
<summary>🟡 Deployment jellyfin/jellyfin</summary>

```diff
--- a/Deployment/jellyfin/jellyfin
+++ b/Deployment/jellyfin/jellyfin
@@ -11,5 +11,5 @@
         app: jellyfin
     spec:
       containers:
-      - image: jellyfin:1.0.0
+      - image: jellyfin:1.1.0
         name: jellyfin
```

</details>
<details>
<summary>🔴 Service apps/old</summary>

```diff
--- a/Service/apps/old
+++ b/Service/apps/old
@@ -1,13 +0,0 @@
-apiVersion: v1
-kind: Service
-metadata:
-  name: old
-  namespace: apps
-spec:
-  ports:
-  - name: http
-    port: 80
-    targetPort: 8080
-  selector:
-    app: old
-  type: ClusterIP
```

</details>
