#!/usr/bin/env python3
"""Unit tests for the live cluster diff helpers. No cluster access."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cluster_diff  # noqa: E402

SENTINEL = "super-secret-sentinel"


def deployment(name: str, image: str, replicas: int = 1, namespace: str = "apps") -> dict:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": {"app": name}},
            "template": {
                "metadata": {"labels": {"app": name}},
                "spec": {
                    "containers": [
                        {"name": name, "image": image},
                    ]
                },
            },
        },
    }


def configmap(name: str, value: str, namespace: str = "apps") -> dict:
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": namespace},
        "data": {"key": value},
    }


class SanitizeTests(unittest.TestCase):
    def test_list_helmreleases_ignores_testdata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixtures = root / "nested" / "testdata"
            fixtures.mkdir(parents=True)
            for path, name in ((fixtures / "fixture.yaml", "fixture"), (root / "app.yaml", "app")):
                path.write_text(yaml_docs({
                    "apiVersion": "helm.toolkit.fluxcd.io/v2",
                    "kind": "HelmRelease",
                    "metadata": {"name": name, "namespace": "apps"},
                }))
            self.assertEqual(cluster_diff.list_helmreleases(root), [{"namespace": "apps", "name": "app"}])

    def test_sanitize_ignores_output_directory_inside_the_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            (src / "app.yaml").write_text(yaml_docs(deployment("api", "app:1")))
            out = src / "cluster-diff-out"
            out.mkdir()
            (out / "noise.txt").write_text("do not copy")
            dst = out / "sandbox"
            cluster_diff.sanitize_tree(src, dst)
            self.assertTrue((dst / "app.yaml").is_file())
            self.assertFalse((dst / "cluster-diff-out").exists())

    def test_strip_drops_secret_and_rbac_and_keeps_deployment(self):
        text = yaml_docs(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "token", "namespace": "apps"},
                "stringData": {"password": SENTINEL},
            },
            deployment("api", "app:1"),
            {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "ClusterRole",
                "metadata": {"name": "admin"},
                "rules": [{"verbs": ["*"], "resources": ["*"], "apiGroups": ["*"]}],
            },
        )
        stripped, counts = cluster_diff.strip_text(text)
        self.assertEqual(counts["secrets"], 1)
        self.assertEqual(counts["rbac"], 1)
        self.assertNotIn(SENTINEL, stripped)
        self.assertNotIn("kind: Secret", stripped)
        self.assertNotIn("kind: ClusterRole", stripped)
        docs = cluster_diff.load_docs(stripped)
        self.assertEqual([cluster_diff.kind_of(doc) for doc in docs], ["Deployment"])
        self.assertEqual(docs[0]["spec"]["template"]["spec"]["containers"][0]["image"], "app:1")

    def test_sanitize_tree_removes_secret_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            nested = src / "kubernetes" / "components" / "demo"
            nested.mkdir(parents=True)
            (nested / "secret.sops.yaml").write_text(
                yaml_docs(
                    {
                        "apiVersion": "v1",
                        "kind": "Secret",
                        "metadata": {"name": "token", "namespace": "apps"},
                        "stringData": {"password": SENTINEL},
                        "sops": {"mac": "ENC[AES256_GCM,data:aaaa,iv:bbbb,tag:cccc,type:str]"},
                    }
                )
            )
            (nested / "app.yaml").write_text(
                yaml_docs(
                    deployment("api", "app:1"),
                    {
                        "apiVersion": "rbac.authorization.k8s.io/v1",
                        "kind": "RoleBinding",
                        "metadata": {"name": "bind", "namespace": "apps"},
                    },
                )
            )
            dst = Path(tmp) / "dst"
            counts = cluster_diff.sanitize_tree(src, dst)
            self.assertEqual(counts["secrets"], 1)
            self.assertEqual(counts["rbac"], 1)
            blob = "\n".join(path.read_text() for path in dst.rglob("*") if path.is_file())
            self.assertNotIn(SENTINEL, blob)
            self.assertNotIn("ENC[AES256_GCM", blob)
            self.assertFalse((dst / "kubernetes" / "components" / "demo" / "secret.sops.yaml").exists())
            kept = cluster_diff.load_docs((dst / "kubernetes" / "components" / "demo" / "app.yaml").read_text())
            self.assertEqual([cluster_diff.kind_of(doc) for doc in kept], ["Deployment"])

    def test_sanitize_strips_files_when_destination_is_inside_cluster_diff_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "repo"
            nested = src / "kubernetes" / "components" / "demo"
            nested.mkdir(parents=True)
            (nested / "secret.sops.yaml").write_text(
                yaml_docs(
                    {
                        "apiVersion": "v1",
                        "kind": "Secret",
                        "metadata": {"name": "token", "namespace": "apps"},
                    }
                )
            )
            (nested / "policy.yaml").write_text(
                yaml_docs(
                    {
                        "apiVersion": "admissionregistration.k8s.io/v1",
                        "kind": "ValidatingAdmissionPolicy",
                        "metadata": {"name": "ci-cluster-diff-dry-run-only"},
                    }
                )
            )
            dst = src / "cluster-diff-out" / "sandbox"
            counts = cluster_diff.sanitize_tree(src, dst)
            self.assertEqual(counts["secrets"], 1)
            self.assertEqual(counts["policies"], 1)
            kept = list((dst / "kubernetes").rglob("*.yaml"))
            self.assertEqual(kept, [])

    def test_list_helmreleases_skips_testdata_fixtures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "kubernetes" / "components" / "demo"
            real.mkdir(parents=True)
            (real / "hr.yaml").write_text(
                yaml_docs(
                    {
                        "apiVersion": "helm.toolkit.fluxcd.io/v2",
                        "kind": "HelmRelease",
                        "metadata": {"name": "real", "namespace": "apps"},
                    }
                )
            )
            fixture = root / "scripts" / "ci" / "testdata" / "warnings"
            fixture.mkdir(parents=True)
            (fixture / "releases.yaml").write_text(
                yaml_docs(
                    {
                        "apiVersion": "helm.toolkit.fluxcd.io/v2",
                        "kind": "HelmRelease",
                        "metadata": {"name": "paused", "namespace": "apps"},
                    }
                )
            )
            found = cluster_diff.list_helmreleases(root)
            self.assertEqual(found, [{"namespace": "apps", "name": "real"}])


class InventoryTests(unittest.TestCase):
    def test_parse_core_apps_and_underscores(self):
        self.assertEqual(
            cluster_diff.parse_inventory_id("default_my-config__ConfigMap"),
            ("default", "my-config", "", "ConfigMap"),
        )
        self.assertEqual(
            cluster_diff.parse_inventory_id("jellyfin_jellyfin_apps_Deployment"),
            ("jellyfin", "jellyfin", "apps", "Deployment"),
        )
        self.assertEqual(
            cluster_diff.parse_inventory_id("ns_my_name_apps_Deployment"),
            ("ns", "my_name", "apps", "Deployment"),
        )
        self.assertEqual(
            cluster_diff.parse_inventory_id("_ci-cluster-diff_rbac.authorization.k8s.io_ClusterRole"),
            ("", "ci-cluster-diff", "rbac.authorization.k8s.io", "ClusterRole"),
        )

    def test_deletions_skip_secrets_and_rbac(self):
        inventory = [
            {
                "apiVersion": "kustomize.toolkit.fluxcd.io/v1",
                "kind": "Kustomization",
                "metadata": {"name": "components", "namespace": "flux-system"},
                "status": {
                    "inventory": {
                        "entries": [
                            {"id": "apps_api_apps_Deployment", "v": "v1"},
                            {"id": "apps_gone_apps_Deployment", "v": "v1"},
                            {"id": "apps_token__Secret", "v": "v1"},
                            {"id": "_admin_rbac.authorization.k8s.io_ClusterRole", "v": "v1"},
                        ]
                    }
                },
            }
        ]
        built = [deployment("api", "app:2")]
        deleted = cluster_diff.deleted_from_inventory(inventory, built)
        self.assertEqual(
            [(item["kind"], item["namespace"], item["name"]) for item in deleted],
            [("Deployment", "apps", "gone")],
        )
        report = cluster_diff.format_deletions(deleted)
        self.assertIn("Deployment.apps/apps/gone", report)
        self.assertNotIn("apps/token", report)
        self.assertNotIn("ClusterRole/", report)


class RolloutTests(unittest.TestCase):
    def test_template_change_rolls_and_replica_change_does_not(self):
        live = [deployment("api", "app:1", replicas=1), deployment("web", "web:1", replicas=2)]
        desired = [deployment("api", "app:2", replicas=1), deployment("web", "web:1", replicas=3)]
        report = cluster_diff.rollout_report(desired, live)
        self.assertIn("Deployment/apps/api | WILL ROLL — pod template changed", report)
        self.assertIn("Deployment/apps/web | no roll — spec changed outside the pod template", report)
        self.assertNotIn("Deployment/apps/web | WILL ROLL", report)

    def test_new_workload_rolls(self):
        report = cluster_diff.rollout_report([deployment("api", "app:1")], [])
        self.assertIn("Deployment/apps/api | new — WILL ROLL", report)

    def test_deleted_workload_is_listed(self):
        report = cluster_diff.rollout_report([], [], [("StatefulSet", "apps", "db")])
        self.assertIn("StatefulSet/apps/db | deleted", report)
        self.assertNotIn("WILL ROLL", report)

    def test_unchanged_template_is_quiet(self):
        workload = deployment("api", "app:1")
        report = cluster_diff.rollout_report([workload], [workload])
        self.assertIn("No Deployment, StatefulSet, or DaemonSet", report)

    def test_configmap_reference_does_not_roll_by_itself(self):
        live_deploy = deployment("api", "app:1")
        desired_deploy = deployment("api", "app:1")
        desired_deploy["spec"]["template"]["spec"]["containers"][0]["envFrom"] = [
            {"configMapRef": {"name": "api-config"}}
        ]
        # Same reference on the live object, so the template did not change.
        live_deploy["spec"]["template"]["spec"]["containers"][0]["envFrom"] = [
            {"configMapRef": {"name": "api-config"}}
        ]
        desired = [
            desired_deploy,
            configmap("api-config", "new"),
            configmap("unused", "new"),
        ]
        live = [
            live_deploy,
            configmap("api-config", "old"),
            configmap("unused", "old"),
        ]
        report = cluster_diff.rollout_report(desired, live)
        self.assertNotIn("WILL ROLL", report)
        self.assertIn("ConfigMap apps/api-config data changed", report)
        self.assertIn("referenced by Deployment/apps/api", report)
        self.assertIn("Pods still do not roll unless the pod template itself changes", report)
        self.assertIn("ConfigMap apps/unused data changed", report)
        self.assertIn("not referenced by any pod template", report)
        self.assertIn(cluster_diff.CONFIGMAP_NOTE, report)
        self.assertNotIn("new-value-should-not-be-required", report)

    def test_checksum_annotation_rolls(self):
        live = deployment("api", "app:1")
        desired = deployment("api", "app:1")
        desired["spec"]["template"]["metadata"]["annotations"] = {"checksum/config": "abc"}
        report = cluster_diff.rollout_report([desired], [live])
        self.assertIn("WILL ROLL — pod template changed", report)

    def test_bookkeeping_metadata_does_not_roll(self):
        live = deployment("api", "app:1")
        desired = deployment("api", "app:1")
        live["spec"]["template"]["metadata"]["creationTimestamp"] = None
        live["spec"]["template"]["metadata"]["managedFields"] = [{"manager": "kube-controller"}]
        report = cluster_diff.rollout_report([desired], [live])
        self.assertIn("No Deployment, StatefulSet, or DaemonSet", report)


class FluxErrorTests(unittest.TestCase):
    def test_secret_and_rbac_query_failures_are_ignorable(self):
        text = textwrap.dedent(
            """
            error: 2 errors occurred:
            \t* Secret/pihole/pihole-password query failed: secrets "pihole-password" is forbidden
            \t* ClusterRole/cluster-admin query failed: clusterroles.rbac.authorization.k8s.io is forbidden
            """
        )
        self.assertTrue(cluster_diff.flux_errors_are_ignorable(text))

    def test_other_errors_are_not_ignorable(self):
        text = 'Secret/apps/token query failed: forbidden\nDeployment/apps/api query failed: timeout'
        self.assertFalse(cluster_diff.flux_errors_are_ignorable(text))
        self.assertFalse(cluster_diff.flux_errors_are_ignorable(""))
        self.assertFalse(cluster_diff.flux_errors_are_ignorable("failed to build kustomization"))
        text = (
            'ValidatingAdmissionPolicy/ci-cluster-diff-dry-run-only query failed: '
            'validatingadmissionpolicies.admissionregistration.k8s.io is forbidden'
        )
        self.assertTrue(cluster_diff.flux_errors_are_ignorable(text))

    def test_aggregated_forbidden_dry_run_of_skipped_kinds_is_ignorable(self):
        text = (
            "✗ [ClusterRole/ci-cluster-diff dry-run failed (Forbidden): "
            'clusterroles.rbac.authorization.k8s.io "ci-cluster-diff" is forbidden, '
            "Secret/tailscale/operator-oauth dry-run failed (Forbidden): "
            'secrets "operator-oauth" is forbidden, '
            "ValidatingAdmissionPolicy/ci-cluster-diff-dry-run-only dry-run failed (Forbidden): "
            'validatingadmissionpolicies.admissionregistration.k8s.io is forbidden]'
        )
        self.assertTrue(cluster_diff.flux_errors_are_ignorable(text))
        mixed = text + " Deployment/apps/api dry-run failed (Invalid): spec.replicas: Invalid value"
        self.assertFalse(cluster_diff.flux_errors_are_ignorable(mixed))

    def test_created_kustomization_parser(self):
        text = "\x1b[32m► Kustomization/flux-system/demo created\x1b[0m\n► Deployment/apps/api drifted\n"
        self.assertEqual(
            cluster_diff.parse_created_kustomizations(text),
            [("flux-system", "demo")],
        )


class CommentTests(unittest.TestCase):
    def test_fixture_posts_resource_table_and_keeps_diffs_in_artifact(self):
        import live_comment

        fixture = Path(__file__).resolve().parent / "testdata" / "comment"
        desired = cluster_diff.load_docs((fixture / "desired.yaml").read_text())
        live = cluster_diff.load_docs((fixture / "live.yaml").read_text())
        deleted = json.loads((fixture / "deleted.json").read_text())
        owners = live_comment.parse_owners((fixture / "owners.tsv").read_text())
        records = live_comment.collect_changes(desired, live, deleted, owners)
        posted, full = live_comment.render_resource_comment(
            records,
            sha="abc123",
            run_url="https://example.test/run/1",
            skipped={"secrets": 9, "rbac": 4},
        )

        self.assertEqual(
            [item["resource"] for item in records],
            ["demo", "apps/notes", "apps/api", "jellyfin/jellyfin", "apps/old"],
        )
        self.assertEqual(
            posted.split("\n\n")[0].splitlines(),
            [
                "| Action | Kind | Namespace/Name | Owner |",
                "| --- | --- | --- | --- |",
                "| 🟢 | Namespace | demo | unknown |",
                "| 🟡 | ConfigMap | apps/notes | Kustomization/flux-system/components |",
                "| 🟡 | Deployment | apps/api | Kustomization/flux-system/components |",
                "| 🟡 | Deployment | jellyfin/jellyfin | HelmRelease/jellyfin/jellyfin |",
                "| 🔴 | Service | apps/old | Kustomization/flux-system/components |",
            ],
        )
        for omitted in ("<details>", "WILL ROLL", "abc123", "Secrets omitted", "Changes |"):
            self.assertNotIn(omitted, posted)
        self.assertIn("[Workflow run](https://example.test/run/1)", posted)
        self.assertIn("⚠️ **Will restart (1):** `jellyfin/jellyfin`", posted)
        self.assertEqual(full.count("<details>"), 5)
        self.assertIn("jellyfin:1.1.0", full)
        self.assertIn("spec.replicas", full)
        self.assertIn("Secrets omitted: 9", full)

    def test_comment_redacts_secret_material(self):
        import live_comment

        records = [
            {
                "action": "changed",
                "emoji": "🟡",
                "kind": "ConfigMap",
                "namespace": "apps",
                "name": "notes",
                "resource": "apps/notes",
                "owner": "Kustomization/flux-system/components",
                "will_roll": "",
                "hint": "data.password",
                "diff": "password: " + SENTINEL + "\nmac: ENC[AES256_GCM,data:aaaa,iv:bbbb,tag:cccc,type:str]\n",
            }
        ]
        posted, full = live_comment.render_resource_comment(records, failure="-----BEGIN AGE ENCRYPTED FILE-----\nsecret\n-----END AGE ENCRYPTED FILE-----\n")
        self.assertNotIn(SENTINEL, posted)
        self.assertNotIn("ENC[AES256_GCM", posted)
        self.assertNotIn("BEGIN AGE ENCRYPTED FILE", posted)
        self.assertIn("[redacted]", full)
        self.assertNotIn("BEGIN AGE ENCRYPTED FILE", full)

    def test_server_defaults_and_helm_hooks_are_quiet(self):
        import live_comment

        desired = deployment("api", "app:1")
        desired["spec"]["template"]["spec"]["containers"][0]["resources"] = {
            "limits": {"cpu": "1000m", "memory": "1Gi", "squat.ai/conbee": 1}
        }
        live = deployment("api", "app:1")
        container = live["spec"]["template"]["spec"]["containers"][0]
        container["ports"] = [{"containerPort": 80, "name": "http", "protocol": "TCP"}]
        container["livenessProbe"] = {
            "failureThreshold": 3,
            "periodSeconds": 10,
            "successThreshold": 1,
            "timeoutSeconds": 1,
            "httpGet": {"path": "/healthz", "port": "http", "scheme": "HTTP"},
        }
        container["resources"] = {"limits": {"cpu": "1", "memory": "1Gi", "squat.ai/conbee": "1"}}
        live["metadata"]["annotations"] = {
            "meta.helm.sh/release-name": "api",
            "meta.helm.sh/release-namespace": "apps",
        }
        live["spec"]["template"]["spec"]["serviceAccount"] = "api"
        live["spec"]["template"]["spec"]["serviceAccountName"] = "api"
        desired["spec"]["template"]["spec"]["containers"][0]["ports"] = [
            {"containerPort": 80, "name": "http"}
        ]
        desired["spec"]["template"]["spec"]["containers"][0]["livenessProbe"] = {
            "httpGet": {"path": "/healthz", "port": "http"}
        }
        desired["spec"]["template"]["spec"]["serviceAccountName"] = "api"
        hook = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {
                "name": "admission-create",
                "namespace": "monitoring",
                "annotations": {"helm.sh/hook": "pre-install,pre-upgrade"},
            },
        }
        records = live_comment.collect_changes([desired, hook], [live], [])
        self.assertEqual(records, [])


class DryRunTests(unittest.TestCase):
    def test_per_object_json_empty_failure_and_timeout(self):
        names = ("first", "empty", "failed", "invalid", "timeout", "last")
        docs = [deployment(name, "api:2") for name in names]

        def kubectl(command, *, stdout, stderr, timeout, check):
            self.assertEqual(command[:2], ["kubectl", "apply"])
            self.assertIn("--field-manager=helm-controller", command)
            self.assertEqual(command[-4:-1], ["-o", "json", "-f"])
            self.assertEqual(timeout, 60)
            self.assertFalse(check)
            doc, = cluster_diff.load_docs(Path(command[-1]).read_text())
            name = doc["metadata"]["name"]
            if name == "timeout":
                raise subprocess.TimeoutExpired(command, timeout)
            if name == "failed":
                stderr.write("admission rejected the object")
                return subprocess.CompletedProcess(command, 1)
            if name == "invalid":
                stdout.write("{}")
            elif name == "empty":
                stdout.write(" \n")
            else:
                doc["spec"]["replicas"] = 3
                json.dump(doc, stdout)
            return subprocess.CompletedProcess(command, 0)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, merged, unchanged, errors, changes = (
                root / name for name in ("source.yaml", "merged.yaml", "unchanged.txt", "errors.txt", "changes.json")
            )
            source.write_text(yaml_docs(*docs))
            report, log = io.StringIO(), io.StringIO()
            with patch.object(cluster_diff.subprocess, "run", side_effect=kubectl) as run:
                with redirect_stdout(report), redirect_stderr(log):
                    self.assertEqual(cluster_diff.main([
                        "dry-run-merge", "--input", str(source), "--manager", "helm-controller",
                        "--dest", str(merged), "--unchanged", str(unchanged), "--errors", str(errors),
                    ]), 0)
                self.assertEqual(run.call_count, len(names))
            self.assertEqual(unchanged.read_text(), "Deployment/apps/empty\n")
            parsed = cluster_diff.load_docs(merged.read_text())
            self.assertEqual([doc["metadata"]["name"] for doc in parsed], ["first", "last"])
            self.assertEqual([doc["spec"]["replicas"] for doc in parsed], [3, 3])
            self.assertIn("input=6 docs, merged=2 docs, empty=1, failures=3", log.getvalue())
            self.assertIn("Deployment/apps/empty", log.getvalue())
            self.assertIn("Deployment/apps/failed", report.getvalue())
            self.assertIn("expected a Kubernetes object", report.getvalue())
            self.assertIn("timed out", report.getvalue())
            self.assertIn("admission rejected", errors.read_text())

            live = root / "live.yaml"
            live.write_text(yaml_docs(*(deployment(name, "api:1") for name in names)))
            log = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(log):
                self.assertEqual(cluster_diff.main([
                    "diff-resources", "--source", str(source), "--merged", str(merged), "--live", str(live),
                    "--unchanged", str(unchanged), "--output", str(changes),
                ]), 0)
            records = json.loads(changes.read_text())
            self.assertEqual({item["name"] for item in records}, set(names) - {"empty"})
            self.assertIn("Source reported unchanged (empty dry-run output): 1", log.getvalue())


class ClusterScopedDiffTests(unittest.TestCase):
    def test_connector_matches_dry_run_live_and_inventory(self):
        for group in ("tailscale.com", "example.com"):
            with self.subTest(group=group), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                live = {
                    "apiVersion": f"{group}/v1alpha1",
                    "kind": "Connector",
                    "metadata": {"name": "ts-home-cidr"},
                    "spec": {"hostname": "ts-home-cidr"},
                }
                merged = {**live, "spec": {**live["spec"], "exitNode": False}}
                source = {**live, "metadata": {**live["metadata"], "namespace": "tailscale"}}
                inventory = {
                    "apiVersion": "kustomize.toolkit.fluxcd.io/v1",
                    "kind": "Kustomization",
                    "metadata": {"name": "tailscale", "namespace": "flux-system"},
                    "status": {"inventory": {"entries": [
                        {"id": f"_ts-home-cidr_{group}_Connector", "v": "v1alpha1"},
                    ]}},
                }
                for name, doc in (("source", source), ("merged", merged), ("live", merged), ("inventory", inventory)):
                    (root / f"{name}.yaml").write_text(yaml_docs(doc))
                self.assertEqual(
                    cluster_diff.deleted_from_inventory([inventory], [source], {(group, "Connector")}), []
                )
                (root / "owners.tsv").write_text("Connector\ttailscale\tts-home-cidr\tHelmRelease/apps/test\n")
                args = [
                    "diff-resources", "--source", str(root / "source.yaml"), "--built", str(root / "source.yaml"),
                    "--merged", str(root / "merged.yaml"), "--live", str(root / "live.yaml"),
                    "--inventory", str(root / "inventory.yaml"), "--owners", str(root / "owners.tsv"),
                    "--output", str(root / "changes.json"),
                ]
                if group != "tailscale.com":
                    (root / "scopes.txt").write_text(f"{group}\tConnector\n")
                    args.extend(("--cluster-scoped", str(root / "scopes.txt")))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(cluster_diff.main(args), 0)
                    self.assertEqual(json.loads((root / "changes.json").read_text()), [])

                    (root / "live.yaml").write_text(yaml_docs({
                        **merged, "spec": {**merged["spec"], "hostname": "old-hostname"},
                    }))
                    self.assertEqual(cluster_diff.main(args), 0)
                record, = json.loads((root / "changes.json").read_text())
                self.assertEqual(record["action"], "changed")
                self.assertEqual(record["resource"], "ts-home-cidr")
                self.assertEqual(record["owner"], "HelmRelease/apps/test")


class WarningTests(unittest.TestCase):
    def test_warnings_round_trip_for_changes_and_empty_diff(self):
        fixture = Path(__file__).resolve().parent / "testdata" / "warnings"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            changes, warnings, comment = (root / name for name in ("changes.json", "warnings.json", "comment.md"))
            empty = root / "empty.txt"
            empty.write_text("".join(
                f"Deployment/apps/{name}\n" for name in ("direct", "via-release", "paused-release", "disabled-label")
            ))
            args = [
                "diff-resources", "--source", str(fixture / "desired.yaml"), "--live", str(fixture / "live.yaml"),
                "--inventory", str(fixture / "inventory.yaml"), "--helmreleases", str(fixture / "releases.yaml"),
                "--owners", str(fixture / "owners.tsv"), "--warnings", str(warnings), "--output", str(changes),
            ]
            comment_args = [
                "comment", "--changes", str(changes), "--warnings", str(warnings), "--output", str(comment),
            ]
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(cluster_diff.main(args), 0)
            records = {item["name"]: item for item in json.loads(changes.read_text())}
            self.assertEqual(records["direct"]["suspended"], "Kustomization/flux-system/paused")
            self.assertEqual(records["via-release"]["suspended"], "Kustomization/flux-system/paused")
            self.assertEqual(records["paused-release"]["suspended"], "HelmRelease/apps/paused")
            self.assertTrue(records["via-release"]["reconcile_disabled"])
            self.assertTrue(records["disabled-label"]["reconcile_disabled"])
            self.assertEqual(json.loads(warnings.read_text())["held_back"], 4)

            self.assertEqual(cluster_diff.main(comment_args), 0)
            posted = comment.read_text()
            self.assertIn("| Action | Kind | Namespace/Name | Owner |", posted)
            self.assertIn("⚠️ **Will restart", posted)
            self.assertIn("⏸️ **Reconciliation paused", posted)
            self.assertNotIn("### ⚠️ Warnings", posted)
            self.assertNotIn("reconcile disabled", posted)

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(cluster_diff.main(args + ["--unchanged", str(empty)]), 0)
            self.assertEqual(cluster_diff.main(comment_args), 0)
            self.assertEqual(json.loads(changes.read_text()), [])
            self.assertTrue(comment.read_text().startswith("No resources would change.\n"))
            self.assertNotIn("Warnings", comment.read_text())

    def test_warning_excerpt_stays_in_artifact(self):
        import live_comment

        records = live_comment.collect_changes([configmap("notes", "x" * 70000)], [])
        warnings = {"reconcile_disabled": [f"ConfigMap/apps/disabled-{i:02d}" for i in range(17)]}
        posted, full = live_comment.render_resource_comment(records, warnings=warnings)
        self.assertLessEqual(len(posted), 60000)
        self.assertGreater(len(full), 60000)
        self.assertIn("disabled-14, +2 more", full)
        self.assertNotIn("disabled-15", posted)
        self.assertNotIn("Warnings", posted)
        self.assertNotIn("disabled-14", posted)
        plain, _ = live_comment.render_resource_comment([])
        self.assertNotIn("### ⚠️ Warnings", plain)



    def test_posted_comment_layout_warnings_incomplete_cap_and_footer(self):
        import capacity
        import live_comment

        records = []
        for i in range(8):
            records.append({
                "action": "changed",
                "emoji": "🟡",
                "kind": "Deployment",
                "namespace": "apps",
                "name": f"api-{i}",
                "resource": f"apps/api-{i}",
                "owner": "Kustomization/flux-system/apps",
                "will_roll": "WILL ROLL" if i < 6 else "no",
                "hint": "spec.template",
                "diff": "",
            })
        records.append({
            "action": "changed",
            "emoji": "🟡",
            "kind": "ConfigMap",
            "namespace": "apps",
            "name": "config",
            "resource": "apps/config",
            "owner": "HelmRelease/apps/paused",
            "will_roll": "",
            "hint": "data",
            "diff": "",
        })
        warnings = {
            "suspended": ["HelmRelease/apps/paused", "HelmRelease/apps/other"],
            "reconcile_disabled": [
                "ConfigMap/apps/disabled-a",
                "ConfigMap/apps/disabled-b",
                "Kustomization/flux-system/held",
            ],
            "held_back": 3,
        }
        run_url = "https://example.test/actions/runs/99"
        posted, _full = live_comment.render_resource_comment(
            records,
            run_url=run_url,
            failure="Could not list deployments.apps.\nCould not list statefulsets.apps.\n",
            warnings=warnings,
        )
        incomplete = (
            "⚠️ **Incomplete:** couldn't list `deployments.apps`, `statefulsets.apps`, "
            f"so some changes may be missing. [See the logs]({run_url})"
        )
        restart = (
            "⚠️ **Will restart (6):** `apps/api-0`, `apps/api-1`, `apps/api-2`, `apps/api-3`, "
            "`apps/api-4` and 1 more"
        )
        paused = (
            "⏸️ **Reconciliation paused (5):** ConfigMap `apps/disabled-a`, `apps/disabled-b`, "
            "HelmRelease `apps/other`, `apps/paused`, Kustomization `flux-system/held`"
        )
        footer = f"[Workflow run]({run_url})"
        # Order: table, incomplete, warnings, capacity, footer
        table_end = posted.index("\n\n")
        self.assertTrue(posted.startswith("| Action | Kind | Namespace/Name | Owner |"))
        self.assertIn("| 🟡 | Deployment | apps/api-0 | Kustomization/flux-system/apps |", posted)
        self.assertEqual(
            posted[table_end:],
            f"\n\n{incomplete}\n\n{restart}\n\n{paused}\n\n{live_comment.capacity.UNAVAILABLE}\n\n{footer}\n",
        )

    def test_posted_table_is_capped_and_stays_under_github_limit(self):
        import capacity
        import live_comment

        records = []
        blob = "x" * 2000
        for i in range(80):
            records.append({
                "action": "changed",
                "emoji": "🟡",
                "kind": "ConfigMap",
                "namespace": "apps",
                "name": f"cm-{i:03d}",
                "resource": f"apps/cm-{i:03d}",
                "owner": "Kustomization/flux-system/apps",
                "will_roll": "",
                "hint": "data",
                "diff": blob,
            })
        run_url = "https://example.test/actions/runs/80"
        posted, full = live_comment.render_resource_comment(records, run_url=run_url)
        self.assertLess(len(posted), 65536)
        self.assertGreater(len(full), 65536)
        rows = [line for line in posted.splitlines() if line.startswith("| 🟡 |")]
        self.assertEqual(len(rows), 50)
        overflow = "… and 30 more. The full list is in the [run artifact](https://example.test/actions/runs/80)."
        self.assertIn(overflow, posted)
        self.assertIn("apps/cm-049", posted)
        self.assertNotIn("apps/cm-050", posted)
        self.assertIn("apps/cm-079", full)
        self.assertTrue(posted.endswith(f"[Workflow run]({run_url})\n"))
        table_block, overflow_block, rest = posted.split("\n\n", 2)
        self.assertTrue(table_block.startswith("| Action |"))
        self.assertEqual(overflow_block, overflow)
        self.assertTrue(rest.startswith(capacity.UNAVAILABLE))



def yaml_docs(*docs: dict) -> str:
    return cluster_diff.dump_docs(list(docs))


if __name__ == "__main__":
    unittest.main()
