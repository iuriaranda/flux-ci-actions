from __future__ import annotations

import io
import json
import re
from decimal import Decimal
import os
import tempfile
import unittest
from unittest.mock import patch
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import yaml

import capacity
import cluster_diff


def container(cpu: str, memory: str = "1Gi", **extra: str) -> dict:
    return {"resources": {"requests": {"cpu": cpu, "memory": memory, **extra}}}


def pod_spec(cpu: str, memory: str = "1Gi", **fields: dict) -> dict:
    return {"containers": [container(cpu, memory)], **fields}


def resource(kind: str, name: str, spec: dict, **other: dict) -> dict:
    return {"kind": kind, "metadata": {"name": name, "namespace": "apps"}, "spec": spec, **other}


def node(name: str, **labels: str) -> dict:
    return {
        "kind": "Node",
        "metadata": {"name": name, "labels": labels},
        "spec": {},
        "status": {
            "conditions": [{"type": "Ready", "status": "True"}],
            "allocatable": {"cpu": "2", "memory": "4Gi", "ephemeral-storage": "20Gi"},
        },
    }


def pod(name: str, spec: dict, *, by: tuple[str, str] | None = None, phase: str = "Running") -> dict:
    doc = resource("Pod", name, spec, status={"phase": phase})
    if by:
        kind, parent = by
        doc["metadata"]["ownerReferences"] = [{"kind": kind, "name": parent, "controller": True}]
        if kind == "ReplicaSet":
            doc["metadata"]["labels"] = {"pod-template-hash": parent.rsplit("-", 1)[-1]}
    return doc


def workload(kind: str, name: str, spec: dict, **fields: int) -> dict:
    return resource(kind, name, {"template": {"spec": spec}, **fields})


def claim(name: str, storage_class: str, size: str) -> dict:
    return resource(
        "PersistentVolumeClaim", name,
        {"storageClassName": storage_class, "resources": {"requests": {"storage": size}}},
        status={"phase": "Pending"},
    )


def change(desired: dict | None, current: dict | None = None, rollout: bool = False) -> dict:
    return {"desired": desired, "current": current, "rollout": rollout}


class CapacityTests(unittest.TestCase):
    def test_init_sidecars_and_overhead(self):
        sidecar = {**container("100m", "100Mi"), "restartPolicy": "Always"}
        result = capacity.pod_requests({
            "containers": [container("250m", "200Mi"), container("250m", "100Mi")],
            "initContainers": [container("600m", "100Mi"), sidecar, container("550m", "80Mi")],
            "overhead": {"cpu": "50m", "memory": "20Mi"},
        })
        self.assertEqual(result["cpu"], capacity.quantity("700m"))
        self.assertEqual(result["memory"], capacity.quantity("420Mi"))

    def test_null_optional_pod_fields_are_ignored(self):
        result = capacity.pod_requests({
            "containers": [container("100m", "64Mi")],
            "initContainers": None,
            "overhead": None,
        })
        self.assertEqual(result["cpu"], capacity.quantity("100m"))
        self.assertEqual(result["memory"], capacity.quantity("64Mi"))
        worker = node("pi")
        worker["spec"] = {"taints": None, "unschedulable": None}
        worker["metadata"]["labels"] = None
        self.assertTrue(capacity.eligible({"nodeSelector": None, "tolerations": None, "affinity": None}, worker))

    def test_cpu_memory_and_persistent_storage_after_merge(self):
        before = workload("Deployment", "api", pod_spec("250m"), replicas=1)
        after = workload("Deployment", "api", pod_spec("500m"), replicas=2)
        local = claim("data", "local-path", "5Gi")
        gone = claim("old", "local-path", "1Gi")
        snapshot = {
            "nodes": [node("pi")],
            "pods": [
                pod("api-xyz-1", pod_spec("250m", nodeName="pi"), by=("ReplicaSet", "api-xyz")),
                pod("unrelated", pod_spec("100m", "512Mi", nodeName="pi"), phase="Pending"),
                pod("old", pod_spec("4", "8Gi", nodeName="pi"), phase="Failed"),
            ],
            "persistentvolumeclaims": [
                local, gone, claim("nas", "nfs-csi", "90Gi"), claim("keep", "local-path", "2Gi"),
            ],
        }
        result = capacity.project(snapshot, [
            change(after, before, True), change(claim("data", "local-path", "6Gi"), local),
            change(None, gone), change(claim("new", "local-path", "3Gi")),
        ])
        self.assertEqual(result.used["cpu"], capacity.quantity("1100m"))
        self.assertEqual(result.pool["cpu"] - result.used["cpu"], capacity.quantity("900m"))
        self.assertEqual(result.used["memory"], capacity.quantity("2560Mi"))
        self.assertEqual(result.pool["memory"] - result.used["memory"], capacity.quantity("1536Mi"))
        self.assertEqual(result.storage_used, capacity.quantity("11Gi"))
        self.assertEqual(result.storage_pool - result.storage_used, capacity.quantity("9Gi"))
        self.assertIn("local-path volume requests against node disk", result.caption)
        self.assertIn("nfs-csi volumes are left out because the NAS capacity is unknown", result.caption)
        self.assertEqual(result.verdict, capacity.FITS)
        self.assertEqual(
            capacity.project(snapshot, [change(claim("too-big", "local-path", "30Gi"))]).verdict,
            capacity.NO_FIT,
        )

    def test_daemonset_job_and_cronjob_parallelism(self):
        first = node("first")
        second = node("second")
        second["spec"]["taints"] = [{"effect": "NoSchedule", "key": "dedicated", "value": "other"}]
        snapshot = {"nodes": [first, second], "pods": []}
        ds = workload("DaemonSet", "agent", pod_spec("100m", "64Mi"))
        job = workload("Job", "work", pod_spec("100m", "64Mi"), parallelism=2)
        finished = workload("Job", "finished", pod_spec("100m", "64Mi"))
        finished["status"] = {"conditions": [{"type": "Complete", "status": "True"}]}
        cron = resource("CronJob", "scheduled", {
            "jobTemplate": {"spec": {"parallelism": 3, "template": {"spec": pod_spec("100m", "64Mi")}}},
            "concurrencyPolicy": "Allow",
        })
        result = capacity.project(snapshot, [change(ds), change(job), change(cron), change(finished, finished)])
        self.assertEqual(result.used["cpu"], capacity.quantity("600m"))
        self.assertEqual(result.used["memory"], capacity.quantity("384Mi"))
        self.assertEqual(result.verdict, capacity.FITS)
        self.assertIn("no persistent PVC pool size was available", result.caption)

    def test_rolling_fit_uses_surge_before_old_pod_can_stop(self):
        snapshot = {
            "nodes": [node("pi")],
            "pods": [pod("api-xyz-1", pod_spec("250m", "2Gi", nodeName="pi"), by=("ReplicaSet", "api-xyz"))],
        }
        before = workload("Deployment", "api", pod_spec("250m", "2Gi"))
        small = workload("Deployment", "api", pod_spec("300m", "2Gi"))
        large = workload("Deployment", "api", pod_spec("300m", "3Gi"))
        self.assertEqual(capacity.project(snapshot, [change(small, before, True)]).verdict, capacity.FITS)
        self.assertEqual(capacity.project(snapshot, [change(large, before, True)]).verdict, capacity.NO_FIT)
        large["spec"]["strategy"] = {"type": "Recreate"}
        self.assertEqual(capacity.project(snapshot, [change(large, before, True)]).verdict, capacity.FITS)

    def test_selector_affinity_and_taints(self):
        first, second = node("first", zone="west"), node("second", zone="east")
        second["spec"]["taints"] = [{"effect": "NoSchedule", "key": "dedicated", "value": "batch"}]
        job = workload("Job", "job", pod_spec("1", nodeSelector={"zone": "east"}))
        snapshot = {"nodes": [first, second], "pods": []}
        self.assertEqual(capacity.project(snapshot, [change(job)]).verdict, capacity.NO_FIT)
        spec = job["spec"]["template"]["spec"]
        spec["tolerations"] = [{"key": "dedicated", "value": "batch"}]
        rule = {"key": "zone", "operator": "NotIn", "values": ["east"]}
        spec["affinity"] = {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [{"matchExpressions": [rule]}],
        }}}
        self.assertEqual(capacity.project(snapshot, [change(job)]).verdict, capacity.NO_FIT)
        rule.update(operator="Exists")
        self.assertEqual(capacity.project(snapshot, [change(job)]).verdict, capacity.FITS)

    def test_no_fit_ignores_autoscaler_objects_and_has_no_scale_wording(self):
        pi = node("pi")
        pi["metadata"]["annotations"] = {
            "cluster-autoscaler.kubernetes.io/node-group": "pis",
            "cluster-autoscaler.kubernetes.io/max-size": "2",
        }
        snapshot = {
            "nodes": [pi],
            "pods": [pod("existing", pod_spec("2", nodeName="pi"))],
            "autoscalers": [
                resource("ConfigMap", "cluster-autoscaler-status", {}),
                resource("NodePool", "arm", {"limits": {"cpu": "4", "nodes": 2}}),
            ],
        }
        result = capacity.project(snapshot, [change(workload("Job", "new", pod_spec("1")))])
        self.assertEqual(
            result.verdict,
            "Workloads the PR changes do not fit on the cluster as it stands now.",
        )
        self.assertEqual(result.verdict, capacity.NO_FIT)
        self.assertIsNone(re.search(r"scale|autoscaler|Karpenter", result.verdict, re.I))
        self.assertFalse(hasattr(capacity, "SCALES"))
        self.assertFalse(hasattr(capacity, "can_scale"))

    def test_posted_comment_cli_shape_and_first_run_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            for filename, payload in {
                "nodes": {"kind": "List", "items": [node("pi")]},
                "pods": {"kind": "List", "items": []},
                "persistentvolumeclaims": [claim("data", "local-path", "5Gi")],
            }.items():
                (path / f"{filename}.json").write_text(json.dumps(payload))
            desired = workload("Deployment", "api", pod_spec("150m", "512Mi"))
            desired["metadata"]["labels"] = {"kustomize.toolkit.fluxcd.io/name": "apps"}
            source = path / "desired.yaml"
            source.write_text(yaml.safe_dump(desired))
            records, changes = path / "changes.json", path / "capacity-changes.json"
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(cluster_diff.main([
                    "diff-resources", "--source", str(source), "--output", str(records),
                    "--capacity-changes", str(changes),
                ]), 0)
            output = path / "comment.md"
            args = [
                "comment", "--capacity-dir", tmp, "--capacity-changes", str(changes), "--changes", str(records),
                "--output", str(output), "--run-url", "https://example.test/actions/runs/123", "--sha", "abcdef",
            ]
            self.assertEqual(cluster_diff.main(args), 0)
            table = (
                "| Action | Kind | Namespace/Name | Owner |\n"
                "| --- | --- | --- | --- |\n"
                "| 🟢 | Deployment | apps/api | Kustomization/flux-system/apps |"
            )
            posted = output.read_text()
            self.assertEqual(posted, table + """

⚠️ **Will restart (1):** `apps/api`

```
CPU  [█░░░░░░░░░]   8%
     0.2 / 2 cores (+150m, +7.5%)
Mem  [█░░░░░░░░░]  13%
     0.5 / 4.0 GiB (+512 MiB, +12.5%)
Disk [███░░░░░░░]  25%
     5 / 20 GiB
```
This PR changes CPU by **+150m** (**+7.5%**), memory by **+512 MiB** (**+12.5%** of cluster capacity).

Disk counts local-path volume requests against node disk.

Workloads the PR changes fit on the cluster as it stands now.

[Workflow run](https://example.test/actions/runs/123)
""")
            self.assertTrue(posted.split("```", 2)[1].startswith("\nCPU"))
            (path / "nodes.json").unlink()
            stderr = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                self.assertEqual(cluster_diff.main(args), 1)
            missing = output.read_text()
            self.assertTrue(missing.startswith(f"{table}\n\n⚠️ **Will restart (1):** `apps/api`\n\nCapacity and fit could not be computed"))
            self.assertNotIn("Grant the CI identity read access", missing)
            self.assertNotIn("Grant the CI identity read access", stderr.getvalue())
            (path / "nodes.err").write_text(
                'Error from server (Forbidden): nodes is forbidden: User "system:serviceaccount:ci" '
                'cannot list resource "nodes" in API group "" at the cluster scope\n'
            )
            stderr = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                self.assertEqual(cluster_diff.main(args), 1)
            self.assertEqual(
                output.read_text(),
                f"{table}\n\n⚠️ **Will restart (1):** `apps/api`\n\n{capacity.UNAVAILABLE}\n\n[Workflow run](https://example.test/actions/runs/123)\n",
            )
            self.assertIn("Forbidden", output.read_text())
            self.assertIn("Grant the CI identity read access", stderr.getvalue())
            self.assertIn("::error::", stderr.getvalue())

    def test_fail_on_no_fit_is_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "nodes.json").write_text(json.dumps({"kind": "List", "items": [node("pi")]}))
            (path / "pods.json").write_text(json.dumps({"kind": "List", "items": []}))
            (path / "persistentvolumeclaims.json").write_text(json.dumps([]))
            (path / "csistoragecapacities.json").write_text(json.dumps(
                [{"storageClassName": "local-path", "capacity": "8Gi"}]
            ))
            (path / "capacity-changes.json").write_text(json.dumps([change(claim("large", "local-path", "9Gi"))]))
            output = path / "comment.md"
            args = [
                "comment", "--capacity-dir", tmp, "--capacity-changes", str(path / "capacity-changes.json"),
                "--output", str(output),
            ]
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(cluster_diff.main(args), 0)
            self.assertIn(capacity.NO_FIT, output.read_text())
            try:
                os.environ["CLUSTER_DIFF_FAIL_ON_NO_FIT"] = "true"
                stderr = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                    self.assertEqual(cluster_diff.main(args), 1)
                self.assertIn("CLUSTER_DIFF_FAIL_ON_NO_FIT", stderr.getvalue())
                self.assertIn(capacity.NO_FIT, output.read_text())
            finally:
                os.environ.pop("CLUSTER_DIFF_FAIL_ON_NO_FIT", None)

    def test_csi_pool_takes_precedence_and_overflow_is_clamped(self):
        snapshot = {
            "nodes": [node("pi")], "pods": [],
            "csistoragecapacities": [{"storageClassName": "local-path", "capacity": "8Gi"}],
        }
        result = capacity.project(snapshot, [change(claim("large", "local-path", "9Gi"))])
        self.assertIn("reported CSIStorageCapacity", result.caption)
        self.assertEqual(result.storage_pool, capacity.quantity("8Gi"))
        self.assertEqual(result.verdict, capacity.NO_FIT)
        bars = capacity.bars(result)
        self.assertIn("Disk [██████████] 113%", bars)
        self.assertIn("9 / 8 GiB (+9 GiB, +112.5%)", bars)
        self.assertEqual(
            capacity.summary(result),
            "This PR changes disk by **+9 GiB** (**+112.5%** of cluster capacity).",
        )

    def test_statefulset_checks_the_node_of_each_existing_replica(self):
        snapshot = {
            "nodes": [node("first"), node("second")],
            "pods": [
                pod("db-0", pod_spec("500m", "1Gi", nodeName="first"), by=("StatefulSet", "db")),
                pod("unrelated", pod_spec("500m", "3Gi", nodeName="first")),
            ],
        }
        before = workload("StatefulSet", "db", pod_spec("500m", "1Gi"))
        after = workload("StatefulSet", "db", pod_spec("600m", "2Gi"))
        self.assertEqual(capacity.project(snapshot, [change(after, before, True)]).verdict, capacity.NO_FIT)
        snapshot["pods"].pop()
        self.assertEqual(capacity.project(snapshot, [change(after, before, True)]).verdict, capacity.FITS)


    def test_quantity_suffixes(self):
        cases = {
            "1n": "1e-9", "1u": "1e-6", "1m": "0.001", "500m": "0.5",
            "1k": "1000", "1K": "1000", "1.5k": "1500",
            "1M": "1000000", "1G": "1000000000", "1T": "1e12", "1P": "1e15", "1E": "1e18",
            "100": "100", "1Ki": 1024, "1Mi": 1024 ** 2, "1Gi": 1024 ** 3, "1Ti": 1024 ** 4,
            "2.5Gi": Decimal(25) * (1024 ** 3) / 10,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(capacity.quantity(raw), Decimal(expected))

    def test_requests_default_to_limits_when_unset(self):
        only_limits = {"resources": {"limits": {"cpu": "200m", "memory": "256Mi"}}}
        mixed = {"resources": {"requests": {"cpu": "50m"}, "limits": {"cpu": "200m", "memory": "256Mi"}}}
        sidecar = {**only_limits, "restartPolicy": "Always"}
        result = capacity.pod_requests({
            "containers": [only_limits, mixed],
            "initContainers": [
                {"resources": {"limits": {"cpu": "400m", "memory": "128Mi"}}},
                sidecar,
            ],
        })
        # App: 200m+50m CPU, 256Mi+256Mi memory; sidecar always-on adds 200m/256Mi.
        self.assertEqual(result["cpu"], capacity.quantity("450m"))
        self.assertEqual(result["memory"], capacity.quantity("768Mi"))
        explicit = capacity.pod_requests({"containers": [mixed]})
        self.assertEqual(explicit["cpu"], capacity.quantity("50m"))
        self.assertEqual(explicit["memory"], capacity.quantity("256Mi"))

    def test_cronjob_schedule_only_change_does_not_add_request_delta(self):
        current = resource("CronJob", "nightly", {
            "schedule": "0 2 * * *",
            "jobTemplate": {"spec": {"parallelism": 2, "template": {"spec": pod_spec("500m", "1Gi")}}},
        })
        desired = resource("CronJob", "nightly", {
            "schedule": "0 3 * * *",
            "jobTemplate": {"spec": {"parallelism": 2, "template": {"spec": pod_spec("500m", "1Gi")}}},
        })
        snapshot = {"nodes": [node("pi")], "pods": []}
        result = capacity.project(snapshot, [change(desired, current)])
        self.assertEqual(result.used["cpu"], 0)
        self.assertEqual(result.used["memory"], 0)
        self.assertEqual(result.before["cpu"], 0)
        job = resource("Job", "nightly-123", {})
        job["metadata"]["ownerReferences"] = [{"kind": "CronJob", "name": "nightly", "controller": True}]
        snapshot = {
            "nodes": [node("pi")],
            "pods": [pod("nightly-123-abc", pod_spec("500m", "1Gi", nodeName="pi"), by=("Job", "nightly-123"))],
            "jobs": [job],
        }
        result = capacity.project(snapshot, [change(desired, current)])
        self.assertEqual(result.used["cpu"], capacity.quantity("500m"))
        self.assertEqual(result.used["memory"], capacity.quantity("1Gi"))
        self.assertEqual(result.used["cpu"], result.before["cpu"])

    def test_suspended_cronjob_keeps_active_job_pods_in_used(self):
        current = resource("CronJob", "nightly", {
            "schedule": "0 2 * * *",
            "jobTemplate": {"spec": {"template": {"spec": pod_spec("500m", "512Mi")}}},
        })
        desired = resource("CronJob", "nightly", {
            "schedule": "0 2 * * *",
            "suspend": True,
            "jobTemplate": {"spec": {"template": {"spec": pod_spec("500m", "512Mi")}}},
        })
        job = resource("Job", "nightly-123", {})
        job["metadata"]["ownerReferences"] = [{"kind": "CronJob", "name": "nightly", "controller": True}]
        snapshot = {
            "nodes": [node("pi")],
            "pods": [
                pod("nightly-123-abc", pod_spec("500m", "512Mi", nodeName="pi"), by=("Job", "nightly-123")),
                pod("other", pod_spec("100m", "64Mi", nodeName="pi")),
            ],
            "jobs": [job],
        }
        result = capacity.project(snapshot, [change(desired, current)])
        # Suspend stops new Jobs; the running Job still counts until it finishes.
        self.assertEqual(result.used["cpu"], capacity.quantity("600m"))
        self.assertEqual(result.used["memory"], capacity.quantity("576Mi"))
        self.assertEqual(result.used["cpu"], result.before["cpu"])
        self.assertEqual(result.used["memory"], result.before["memory"])
        desired["spec"]["jobTemplate"]["spec"]["template"]["spec"] = pod_spec("2", "2Gi")
        result = capacity.project(snapshot, [change(desired, current)])
        self.assertEqual(result.used["cpu"], capacity.quantity("600m"))
        self.assertEqual(result.used["memory"], capacity.quantity("576Mi"))

    def test_pod_level_resources_take_precedence_over_containers(self):
        result = capacity.pod_requests({
            "resources": {"requests": {"cpu": "250m", "memory": "1Gi"}},
            "containers": [container("500m", "50Mi"), container("500m", "50Mi")],
            "overhead": {"cpu": "50m", "memory": "20Mi"},
        })
        self.assertEqual(result["cpu"], capacity.quantity("300m"))
        self.assertEqual(result["memory"], capacity.quantity("1044Mi"))
        limits_only = capacity.pod_requests({
            "resources": {"limits": {"cpu": "2", "memory": "256Mi"}},
            "containers": [container("100m", "64Mi")],
        })
        self.assertEqual(limits_only["cpu"], capacity.quantity("2"))
        self.assertEqual(limits_only["memory"], capacity.quantity("256Mi"))
        memory_only = capacity.pod_requests({
            "resources": {"requests": {"memory": "1Gi"}},
            "containers": [container("250m", "64Mi")],
        })
        self.assertEqual(memory_only["cpu"], capacity.quantity("250m"))
        self.assertEqual(memory_only["memory"], capacity.quantity("1Gi"))

    def test_used_counts_only_pods_on_ready_nodes(self):
        down = node("down")
        down["status"]["conditions"] = [{"type": "Ready", "status": "False"}]
        snapshot = {
            "nodes": [node("up"), down],
            "pods": [
                pod("ok", pod_spec("1500m", "1Gi", nodeName="up")),
                pod("stuck", pod_spec("1500m", "3Gi", nodeName="down")),
                pod("pending", pod_spec("100m", "64Mi")),
            ],
        }
        result = capacity.project(snapshot, [])
        self.assertEqual(result.used["cpu"], capacity.quantity("1600m"))
        self.assertEqual(result.used["memory"], capacity.quantity("1088Mi"))
        self.assertEqual(result.pool["cpu"], capacity.quantity("2"))
        self.assertLessEqual(result.used["cpu"], result.pool["cpu"])
        self.assertLessEqual(result.used["memory"], result.pool["memory"])

    def test_capacity_unavailable_reason_matches_the_real_cause(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "nodes.err").write_text(
                'Error from server (Forbidden): nodes is forbidden\n'
            )
            message = cluster_diff.capacity_unavailable_message(
                capacity_dir=tmp, capacity_changes=str(path / "capacity-changes.json"),
            )
            self.assertIn("Forbidden", message)
            self.assertIn("Grant the CI identity read access", message)
            (path / "nodes.err").write_text("net/http: request canceled (Client.Timeout exceeded)\n")
            message = cluster_diff.capacity_unavailable_message(
                capacity_dir=tmp, capacity_changes=str(path / "capacity-changes.json"),
            )
            self.assertRegex(message, r"[Tt]imed out|[Tt]imeout")
            self.assertNotIn("Grant the CI identity read access", message)
            (path / "nodes.err").unlink()
            (path / "nodes.json").write_text(json.dumps({"kind": "List", "items": [node("pi")]}))
            (path / "pods.json").write_text(json.dumps({"kind": "List", "items": []}))
            message = cluster_diff.capacity_unavailable_message(
                capacity_dir=tmp, capacity_changes=str(path / "missing-changes.json"),
            )
            self.assertIn("capacity-changes.json", message)
            self.assertNotIn("Grant the CI identity read access", message)
            message = cluster_diff.capacity_unavailable_message(
                capacity_dir=tmp,
                capacity_changes=str(path / "missing-changes.json"),
                failure="The live cluster diff stopped before producing resource records.",
            )
            self.assertRegex(message, r"diff failed|did not produce")
            self.assertNotIn("Grant the CI identity read access", message)
            message = cluster_diff.capacity_unavailable_message(error=ValueError("bad quantity 'nope'"))
            self.assertIn("bad quantity 'nope'", message)
            self.assertNotIn("Grant the CI identity read access", message)

    def test_project_exception_still_posts_the_table_and_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            bad = pod("api", pod_spec("50m", "64Mi", nodeName="pi"))
            bad["spec"]["containers"][0]["resources"]["requests"]["cpu"] = "nope"
            for filename, payload in {
                "nodes": {"kind": "List", "items": [node("pi")]},
                "pods": {"kind": "List", "items": [bad]},
                "persistentvolumeclaims": [],
            }.items():
                (path / f"{filename}.json").write_text(json.dumps(payload))
            (path / "capacity-changes.json").write_text(json.dumps([]))
            (path / "changes.json").write_text(json.dumps([]))
            output = path / "comment.md"
            stderr = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                self.assertEqual(cluster_diff.main([
                    "comment", "--capacity-dir", tmp,
                    "--capacity-changes", str(path / "capacity-changes.json"),
                    "--changes", str(path / "changes.json"),
                    "--output", str(output),
                ]), 1)
            posted = output.read_text()
            self.assertTrue(posted.startswith("No resources would change.\n\nCapacity and fit could not be computed"))
            self.assertIn("nope", posted)
            self.assertNotIn("Grant the CI identity read access", posted)

    def test_rbac_hint_appends_only_to_forbidden_messages(self):
        hint = "Flux must reconcile ClusterRoleBinding ci-cluster-diff."
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"CLUSTER_DIFF_RBAC_HINT": hint}):
            path = Path(tmp)
            (path / "nodes.err").write_text(
                "Error from server (Forbidden): nodes is forbidden\n"
            )
            message = cluster_diff.capacity_unavailable_message(
                capacity_dir=tmp, capacity_changes=str(path / "capacity-changes.json"),
            )
            self.assertTrue(message.startswith(capacity.UNAVAILABLE))
            self.assertTrue(message.endswith(hint))
            self.assertEqual(message, f"{capacity.UNAVAILABLE} {hint}")
            (path / "nodes.err").unlink()
            (path / "nodes.json").write_text(json.dumps({"kind": "List", "items": [node("pi")]}))
            (path / "pods.json").write_text(json.dumps({"kind": "List", "items": []}))
            (path / "persistentvolumeclaims.err").write_text(
                "Error from server (Forbidden): persistentvolumeclaims is forbidden\n"
            )
            message = cluster_diff.capacity_unavailable_message(
                capacity_dir=tmp, capacity_changes=str(path / "capacity-changes.json"),
            )
            self.assertTrue(message.startswith(capacity.UNAVAILABLE_CLAIMS))
            self.assertEqual(message, f"{capacity.UNAVAILABLE_CLAIMS} {hint}")
            (path / "persistentvolumeclaims.err").write_text(
                "net/http: request canceled (Client.Timeout exceeded)\n"
            )
            message = cluster_diff.capacity_unavailable_message(
                capacity_dir=tmp, capacity_changes=str(path / "capacity-changes.json"),
            )
            self.assertRegex(message, r"[Tt]imed out|[Tt]imeout")
            self.assertNotIn(hint, message)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "nodes.err").write_text(
                "Error from server (Forbidden): nodes is forbidden\n"
            )
            message = cluster_diff.capacity_unavailable_message(
                capacity_dir=tmp, capacity_changes=str(path / "capacity-changes.json"),
            )
            self.assertEqual(message, capacity.UNAVAILABLE)
            self.assertNotIn("ClusterRoleBinding", message)

    def test_capacity_rbac_is_read_only(self):

        path = Path(__file__).parent / "testdata" / "capacity-role.yaml"
        role = yaml.safe_load(path.read_text())
        for group, resource_name in [
            ("", "nodes"), ("", "pods"), ("", "persistentvolumes"), ("storage.k8s.io", "csistoragecapacities"),
        ]:
            verbs = {
                verb for rule in role["rules"]
                if group in rule["apiGroups"] and (resource_name in rule["resources"] or "*" in rule["resources"])
                for verb in rule["verbs"]
            }
            self.assertEqual(verbs, {"get", "list"})
        self.assertFalse(any(
            "" in rule["apiGroups"] and {"secrets", "*"} & set(rule["resources"])
            for rule in role["rules"]
        ))
