#!/usr/bin/env python3
"""Helpers for the live cluster diff workflow.

Secrets are dropped before anything is written. RBAC kinds are dropped because
a server-side dry-run of Role, ClusterRole, RoleBinding, or ClusterRoleBinding
requires escalate and bind, which the CI ClusterRole does not grant.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import yaml

SKIP_KINDS = frozenset(
    {
        "Secret",
        "Role",
        "ClusterRole",
        "RoleBinding",
        "ClusterRoleBinding",
        # The CI role cannot dry-run these. The policy is what denies live writes.
        "ValidatingAdmissionPolicy",
        "ValidatingAdmissionPolicyBinding",
    }
)
RBAC_KINDS = frozenset(
    {"Role", "ClusterRole", "RoleBinding", "ClusterRoleBinding"}
)
WORKLOAD_KINDS = frozenset({"Deployment", "StatefulSet", "DaemonSet"})
FLUX_KS_GROUP = "kustomize.toolkit.fluxcd.io"

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_FLUX_CREATED_KS = re.compile(
    r"Kustomization/(?P<namespace>[^\s/]+)/(?P<name>[^\s/]+)\s+created\b"
)
_FAILURE = re.compile(
    r"(?P<subject>[A-Za-z][\w.-]*(?:/[A-Za-z0-9][\w.-]*)+)"
    r"\s+(?P<how>query failed|dry-run failed)"
    r"(?: \((?P<reason>[^)]+)\))?"
)
_ENC = re.compile(r"ENC\[AES256_GCM,[^\]]*\]")
_CREDENTIAL = re.compile(
    r"(?i)((?:password|passwd|secret|token|private[-_]?key|client[-_]?secret|authorization)\s*[:=]\s*)(\S+)"
)
_AGE_BLOCK = re.compile(
    r"-----BEGIN AGE ENCRYPTED FILE-----.*?-----END AGE ENCRYPTED FILE-----",
    re.DOTALL,
)

CONFIGMAP_NOTE = (
    "ConfigMap-only changes do not roll pods unless the ConfigMap is referenced "
    "from the pod template (a volume, envFrom, env valueFrom, a projected source, "
    "or a template annotation or label). A reference by itself still does not roll "
    "pods; spec.template has to change, for example a checksum annotation."
)

RBAC_NOTE = (
    "Role, ClusterRole, RoleBinding, and ClusterRoleBinding objects are omitted. "
    "Server-side dry-run of those kinds requires escalate and bind, which this "
    "CI identity does not have, so they are not compared and are not reported as "
    "deletions."
)

SECRET_NOTE = (
    "Secret objects are dropped from the build, the Helm render, and this "
    "comment. Secret data is not printed."
)


def load_docs(text: str) -> list[dict]:
    docs = []
    for doc in yaml.safe_load_all(text):
        if isinstance(doc, dict) and doc.get("kind"):
            docs.append(doc)
    return docs


def dump_docs(docs: list[dict]) -> str:
    if not docs:
        return ""
    return yaml.safe_dump_all(docs, sort_keys=False, explicit_start=True)


def kind_of(doc: dict) -> str:
    return str(doc.get("kind") or "")


def split_skipped(docs: list[dict]) -> tuple[list[dict], dict[str, int]]:
    kept: list[dict] = []
    counts = {"secrets": 0, "rbac": 0, "policies": 0}
    for doc in docs:
        kind = kind_of(doc)
        if kind not in SKIP_KINDS:
            kept.append(doc)
            continue
        if kind == "Secret":
            counts["secrets"] += 1
        elif kind in RBAC_KINDS:
            counts["rbac"] += 1
        else:
            counts["policies"] += 1
    return kept, counts


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def redact_text(text: str) -> str:
    text = _AGE_BLOCK.sub("[redacted]", text)
    text = _ENC.sub("[redacted]", text)
    text = _CREDENTIAL.sub(r"\1[redacted]", text)
    return text


def group_of(api_version: str) -> str:
    if not api_version or "/" not in api_version:
        return ""
    return api_version.split("/", 1)[0]


CLUSTER_SCOPED_KINDS = {
    ("", "Namespace"),
    ("", "Node"),
    ("", "PersistentVolume"),
    ("admissionregistration.k8s.io", "MutatingWebhookConfiguration"),
    ("admissionregistration.k8s.io", "ValidatingWebhookConfiguration"),
    ("admissionregistration.k8s.io", "ValidatingAdmissionPolicy"),
    ("admissionregistration.k8s.io", "ValidatingAdmissionPolicyBinding"),
    ("apiextensions.k8s.io", "CustomResourceDefinition"),
    ("apiregistration.k8s.io", "APIService"),
    ("gateway.networking.k8s.io", "GatewayClass"),
    ("networking.k8s.io", "IngressClass"),
    ("node.k8s.io", "RuntimeClass"),
    ("rbac.authorization.k8s.io", "ClusterRole"),
    ("rbac.authorization.k8s.io", "ClusterRoleBinding"),
    ("scheduling.k8s.io", "PriorityClass"),
    ("storage.k8s.io", "StorageClass"),
    ("storage.k8s.io", "CSIDriver"),
    ("storage.k8s.io", "CSINode"),
    ("storage.k8s.io", "VolumeAttachment"),
    ("tailscale.com", "Connector"),
    ("tailscale.com", "DNSConfig"),
    ("tailscale.com", "ProxyClass"),
    ("tailscale.com", "ProxyGroup"),
    ("tailscale.com", "Recorder"),
}


def identity(doc: dict) -> tuple[str, str, str, str]:
    meta = doc.get("metadata") or {}
    return (
        kind_of(doc),
        str(meta.get("namespace") or ""),
        str(meta.get("name") or ""),
        group_of(str(doc.get("apiVersion") or "")),
    )


def parse_inventory_id(entry_id: str) -> tuple[str, str, str, str]:
    """Return (namespace, name, group, kind).

    Flux IDs are ``<namespace>_<name>_<group>_<kind>``. Kind and group do not
    contain underscores, so the last two segments are kind and group and the
    remainder of the middle is the name. An empty group is a core object
    (``default_my-config__ConfigMap``). An empty namespace is cluster-scoped.
    """
    parts = entry_id.split("_")
    if len(parts) < 4 or not parts[-1]:
        raise ValueError(f"unrecognized inventory id {entry_id!r}")
    kind = parts[-1]
    group = parts[-2]
    namespace = parts[0]
    name = "_".join(parts[1:-2])
    if not name:
        raise ValueError(f"unrecognized inventory id {entry_id!r}")
    return namespace, name, group, kind


def _drop_bookkeeping(meta: dict) -> None:
    for key in ("creationTimestamp", "resourceVersion", "uid", "generation", "managedFields"):
        meta.pop(key, None)


def _drop_nulls(value):
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            item = _drop_nulls(item)
            if item is None:
                continue
            cleaned[key] = item
        return cleaned
    if isinstance(value, list):
        return [_drop_nulls(item) for item in value if item is not None]
    return value


def normalize_template(template: dict | None) -> dict:
    if not isinstance(template, dict):
        return {}
    data = copy.deepcopy(template)
    meta = data.get("metadata")
    if isinstance(meta, dict):
        _drop_bookkeeping(meta)
        if not meta:
            data.pop("metadata", None)
    return _drop_nulls(data)


def template_fingerprint(doc: dict) -> str:
    template = ((doc.get("spec") or {}).get("template"))
    return json.dumps(normalize_template(template), sort_keys=True, separators=(",", ":"))


def spec_without_template(doc: dict) -> str:
    spec = copy.deepcopy(doc.get("spec") or {})
    spec.pop("template", None)
    return json.dumps(_drop_nulls(spec), sort_keys=True, separators=(",", ":"))


def _walk_configmap_refs(node, found: set[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in {"configMap", "configMapRef", "configMapKeyRef"} and isinstance(value, dict):
                name = value.get("name")
                if isinstance(name, str) and name:
                    found.add(name)
            else:
                _walk_configmap_refs(value, found)
    elif isinstance(node, list):
        for item in node:
            _walk_configmap_refs(item, found)


def _meta_strings(template: dict) -> list[str]:
    meta = template.get("metadata") or {}
    strings: list[str] = []
    for field in ("annotations", "labels"):
        raw = meta.get(field) or {}
        if isinstance(raw, dict):
            for key, value in raw.items():
                strings.append(str(key))
                if value is not None:
                    strings.append(str(value))
    return strings


def configmap_referenced(template: dict | None, name: str) -> bool:
    if not isinstance(template, dict) or not name:
        return False
    found: set[str] = set()
    _walk_configmap_refs(template, found)
    if name in found:
        return True
    return any(name in item for item in _meta_strings(template))


def workload_key(doc: dict) -> tuple[str, str, str]:
    kind, namespace, name, _group = identity(doc)
    return kind, namespace, name


def index_workloads(docs: list[dict]) -> dict[tuple[str, str, str], dict]:
    indexed = {}
    for doc in docs:
        if kind_of(doc) in WORKLOAD_KINDS:
            indexed[workload_key(doc)] = doc
    return indexed


def index_configmaps(docs: list[dict]) -> dict[tuple[str, str], dict]:
    indexed = {}
    for doc in docs:
        if kind_of(doc) != "ConfigMap":
            continue
        _kind, namespace, name, _group = identity(doc)
        indexed[(namespace, name)] = doc
    return indexed


def configmap_data(doc: dict) -> tuple[str, str]:
    data = doc.get("data") or {}
    binary = doc.get("binaryData") or {}
    return (
        json.dumps(data, sort_keys=True, separators=(",", ":")),
        json.dumps(binary, sort_keys=True, separators=(",", ":")),
    )


def _fmt_workload(kind: str, namespace: str, name: str) -> str:
    if namespace:
        return f"{kind}/{namespace}/{name}"
    return f"{kind}/{name}"


def rollout_report(
    desired_docs: list[dict],
    live_docs: list[dict],
    deleted_workloads: list[tuple[str, str, str]] | None = None,
) -> str:
    """Markdown report of which workloads a dry-run apply would roll.

    ``desired_docs`` should be the server-side dry-run objects so apiserver
    defaults are on both sides of the template comparison. ``deleted_workloads``
    is a list of (kind, namespace, name) Flux would prune.
    """
    desired = index_workloads(desired_docs)
    live = index_workloads(live_docs)
    lines = ["| Workload | Result |", "| --- | --- |"]
    rows = 0

    for key in sorted(desired):
        kind, namespace, name = key
        label = _fmt_workload(kind, namespace, name)
        current = desired[key]
        previous = live.get(key)
        if previous is None:
            lines.append(f"| {label} | new — WILL ROLL |")
            rows += 1
            continue
        if template_fingerprint(current) != template_fingerprint(previous):
            lines.append(f"| {label} | WILL ROLL — pod template changed |")
            rows += 1
            continue
        if spec_without_template(current) != spec_without_template(previous):
            lines.append(f"| {label} | no roll — spec changed outside the pod template |")
            rows += 1

    seen = set()
    for kind, namespace, name in deleted_workloads or []:
        if kind not in WORKLOAD_KINDS:
            continue
        key = (kind, namespace, name)
        if key in desired or key in seen:
            continue
        seen.add(key)
        lines.append(f"| {_fmt_workload(kind, namespace, name)} | deleted |")
        rows += 1

    if rows == 0:
        body = ["No Deployment, StatefulSet, or DaemonSet would be created, deleted, or rolled."]
    else:
        body = lines

    body.extend(_configmap_notes(desired_docs, live_docs))
    return "\n".join(body) + "\n"


def _configmap_notes(desired_docs: list[dict], live_docs: list[dict]) -> list[str]:
    desired = index_configmaps(desired_docs)
    live = index_configmaps(live_docs)
    templates = []
    for doc in desired_docs:
        if kind_of(doc) in WORKLOAD_KINDS:
            templates.append((doc.get("spec") or {}).get("template"))

    notes = []
    for key in sorted(desired):
        namespace, name = key
        current = desired[key]
        previous = live.get(key)
        if previous is not None and configmap_data(current) == configmap_data(previous):
            continue
        where = f"{namespace}/{name}" if namespace else name
        referenced_by = []
        for doc in desired_docs:
            if kind_of(doc) not in WORKLOAD_KINDS:
                continue
            template = (doc.get("spec") or {}).get("template")
            if configmap_referenced(template, name):
                referenced_by.append(_fmt_workload(*workload_key(doc)))
        if previous is None:
            state = "is new"
        else:
            state = "data changed"
        if referenced_by:
            who = ", ".join(referenced_by)
            notes.append(
                f"ConfigMap {where} {state}. It is referenced by {who}. "
                "Pods still do not roll unless the pod template itself changes."
            )
        else:
            notes.append(
                f"ConfigMap {where} {state}. It is not referenced by any pod template "
                "in this diff, so it will not roll pods."
            )
    if notes:
        notes.append(CONFIGMAP_NOTE)
    return notes


def deleted_from_inventory(
    inventory_docs: list[dict],
    built_docs: list[dict],
    cluster_scoped: set[tuple[str, str]] | None = None,
) -> list[dict]:
    """Objects present in a Kustomization inventory and absent from the build.

    Secret and RBAC kinds are not returned. They cannot be read or dry-run by
    this identity, and omitting them from the build must not look like a prune.
    """
    if cluster_scoped is None:
        cluster_scoped = CLUSTER_SCOPED_KINDS
    present = {
        (kind, "" if (group, kind) in cluster_scoped else namespace, name, group)
        for kind, namespace, name, group in map(identity, built_docs)
    }

    deleted = []
    for ks in inventory_docs:
        if kind_of(ks) != "Kustomization":
            continue
        entries = ((ks.get("status") or {}).get("inventory") or {}).get("entries") or []
        ks_meta = ks.get("metadata") or {}
        owner = f"{ks_meta.get('namespace') or ''}/{ks_meta.get('name') or ''}"
        for entry in entries:
            entry_id = entry.get("id") if isinstance(entry, dict) else None
            if not entry_id:
                continue
            try:
                namespace, name, group, kind = parse_inventory_id(entry_id)
            except ValueError:
                continue
            if kind in SKIP_KINDS:
                continue
            if (group, kind) in cluster_scoped:
                namespace = ""
            if (kind, namespace, name, group) in present:
                continue
            deleted.append(
                {
                    "kind": kind,
                    "namespace": namespace,
                    "name": name,
                    "group": group,
                    "version": entry.get("v") or "",
                    "kustomization": owner,
                }
            )
    deleted.sort(key=lambda item: (item["kustomization"], item["kind"], item["namespace"], item["name"]))
    return deleted


def format_deletions(deleted: list[dict]) -> str:
    if not deleted:
        return "No non-Secret, non-RBAC inventory objects are missing from the build.\n"
    lines = [
        "These inventory objects are not in the sanitized build. "
        "Flux would prune them (`spec.prune: true`). "
        "Secrets and RBAC objects are excluded from this list.",
        "",
    ]
    for item in deleted:
        group = item["group"]
        kind = item["kind"]
        label = f"{kind}.{group}" if group else kind
        namespace = item["namespace"]
        name = item["name"]
        where = f"{namespace}/{name}" if namespace else name
        lines.append(f"- {label}/{where} (from Kustomization {item['kustomization']})")
    return "\n".join(lines) + "\n"


def deleted_workload_keys(deleted: list[dict]) -> list[tuple[str, str, str]]:
    keys = []
    for item in deleted:
        if item["kind"] in WORKLOAD_KINDS:
            keys.append((item["kind"], item["namespace"], item["name"]))
    return keys


def iter_yaml_files(root: Path, *, skip_output: bool = True) -> list[Path]:
    """Yield YAML files under ``root``.

    ``skip_output`` keeps a walk of the git checkout from reading
    ``cluster-diff-out``. The sanitized tree is written inside that directory,
    so the walk that strips it must set ``skip_output`` false. Fixture
    directories named ``testdata`` are never included.
    """
    files = []
    output = os.environ.get("CLUSTER_DIFF_OUT")
    output_path = Path(output).resolve() if output else None
    for path in root.rglob("*"):
        if skip_output and output_path and path.resolve().is_relative_to(output_path):
            continue
        if not path.is_file():
            continue
        if path.suffix not in {".yaml", ".yml"}:
            continue
        if ".git" in path.parts or "testdata" in path.parts:
            continue
        if skip_output and "cluster-diff-out" in path.parts:
            continue
        files.append(path)
    return sorted(files)


def sanitize_tree(src: Path, dst: Path) -> dict[str, int]:
    """Copy ``src`` to ``dst`` and remove Secret and RBAC documents."""
    if dst.exists():
        shutil.rmtree(dst)
    ignore_patterns = shutil.ignore_patterns(
        ".git",
        "testdata",
        "__pycache__",
        "*.tmp",
        "cluster-diff-out",
        "cluster-diff-comment.md",
    )

    def ignore(directory, names):
        ignored = set(ignore_patterns(directory, names))
        output = os.environ.get("CLUSTER_DIFF_OUT")
        excluded = {dst.resolve()}
        if output:
            excluded.add(Path(output).resolve())
        ignored.update(name for name in names if (Path(directory) / name).resolve() in excluded)
        return ignored

    shutil.copytree(src, dst, ignore=ignore, symlinks=False)
    totals = {"secrets": 0, "rbac": 0, "policies": 0}
    for path in iter_yaml_files(dst, skip_output=False):
        original = path.read_text()
        try:
            docs = load_docs(original)
        except yaml.YAMLError:
            continue
        if not docs:
            continue
        kept, counts = split_skipped(docs)
        totals["secrets"] += counts["secrets"]
        totals["rbac"] += counts["rbac"]
        totals["policies"] += counts["policies"]
        if counts["secrets"] == 0 and counts["rbac"] == 0 and counts["policies"] == 0:
            continue
        if not kept:
            path.unlink()
            continue
        atomic_write(path, dump_docs(kept))
    return totals


def strip_text(text: str) -> tuple[str, dict[str, int]]:
    kept, counts = split_skipped(load_docs(text))
    return dump_docs(kept), counts


def flatten_docs(docs: list[dict]) -> list[dict]:
    """Expand kubectl ``kind: List`` documents into their items."""
    flat = []
    for doc in docs:
        if kind_of(doc) == "List" and isinstance(doc.get("items"), list):
            api_version = doc.get("apiVersion")
            for item in doc["items"]:
                if not isinstance(item, dict):
                    continue
                if api_version and not item.get("apiVersion"):
                    item["apiVersion"] = api_version
                flat.append(item)
            continue
        flat.append(doc)
    return flat


def list_helmreleases(root: Path) -> list[dict[str, str]]:
    found = []
    for path in iter_yaml_files(root):
        try:
            docs = load_docs(path.read_text())
        except yaml.YAMLError:
            continue
        for doc in docs:
            if kind_of(doc) != "HelmRelease":
                continue
            if not str(doc.get("apiVersion") or "").startswith("helm.toolkit.fluxcd.io/"):
                continue
            meta = doc.get("metadata") or {}
            found.append(
                {
                    "namespace": str(meta.get("namespace") or "default"),
                    "name": str(meta.get("name") or ""),
                }
            )
    found.sort(key=lambda item: (item["namespace"], item["name"]))
    return found


def fetch_targets(
    docs: list[dict], cluster_scoped: set[tuple[str, str]] | None = None
) -> list[tuple[str, str]]:
    """Return ``(kubectl resource, namespaced)`` pairs for a live get."""
    if cluster_scoped is None:
        cluster_scoped = CLUSTER_SCOPED_KINDS
    seen = set()
    targets = []
    for doc in docs:
        kind = kind_of(doc)
        if not kind or kind in SKIP_KINDS or kind == "List":
            continue
        group = group_of(str(doc.get("apiVersion") or ""))
        resource = f"{kind}.{group}" if group else kind
        namespaced = "no" if (group, kind) in cluster_scoped else "yes"
        item = (resource, namespaced)
        if item in seen:
            continue
        seen.add(item)
        targets.append(item)
    return sorted(targets)


def list_kustomizations(root: Path) -> list[dict[str, str]]:
    namespace = os.environ.get("FLUX_NAMESPACE", "flux-system")
    found = []
    for path in iter_yaml_files(root):
        try:
            docs = load_docs(path.read_text())
        except yaml.YAMLError:
            continue
        for doc in docs:
            if kind_of(doc) != "Kustomization":
                continue
            if not str(doc.get("apiVersion") or "").startswith(FLUX_KS_GROUP + "/"):
                continue
            meta = doc.get("metadata") or {}
            spec = doc.get("spec") or {}
            found.append(
                {
                    "namespace": str(meta.get("namespace") or namespace),
                    "name": str(meta.get("name") or ""),
                    "path": str(spec.get("path") or "."),
                    "file": str(path.relative_to(root)),
                }
            )
    found.sort(key=lambda item: (item["namespace"], item["name"], item["file"]))
    return found


def parse_created_kustomizations(text: str) -> list[tuple[str, str]]:
    cleaned = _ANSI.sub("", text)
    created = []
    for match in _FLUX_CREATED_KS.finditer(cleaned):
        created.append((match.group("namespace"), match.group("name")))
    return created


def flux_errors_are_ignorable(text: str) -> bool:
    """True when every Flux error is a skipped kind this role cannot touch.

    Flux 2.10.1 still walks ``status.inventory`` when ``spec.prune`` is true,
    and it server-side dry-runs every object left in the build. Secrets, RBAC,
    and admission policies fail closed. Query failures and Forbidden dry-runs
    of those kinds are expected. Any other failure is not.
    """
    cleaned = _ANSI.sub("", text)
    matches = list(_FAILURE.finditer(cleaned))
    if not matches:
        return False
    for match in matches:
        kind = match.group("subject").split("/", 1)[0]
        if kind not in SKIP_KINDS:
            return False
        if match.group("how") == "dry-run failed" and match.group("reason") != "Forbidden":
            return False
    rest = _FAILURE.sub(" ", cleaned)
    return not re.search(
        r"dry-run failed|query failed|kustomize build failed|timed out",
        rest,
        re.IGNORECASE,
    )


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    note = "\n\n… truncated. The full redacted output is attached to the workflow run.\n"
    return text[: limit - len(note)] + note


def build_comment(
    *,
    records: list[dict] | None = None,
    failure: str = "",
    skipped: dict[str, int] | None = None,
    sha: str = "unknown",
    run_url: str = "",
) -> str:
    """Render the posted comment without a capacity snapshot."""
    import live_comment

    posted, _full = live_comment.render_resource_comment(
        records or [],
        sha=sha,
        run_url=run_url,
        failure=failure,
        skipped=skipped or {},
    )
    return posted


def _cmd_sanitize(args: argparse.Namespace) -> int:
    counts = sanitize_tree(Path(args.src), Path(args.dst))
    if args.counts:
        atomic_write(Path(args.counts), json.dumps(counts))
    return 0


def _cmd_strip_docs(args: argparse.Namespace) -> int:
    if args.input == "-":
        text = sys.stdin.read()
    else:
        text = Path(args.input).read_text()
    stripped, counts = strip_text(text)
    if _ENC.search(stripped) or "BEGIN AGE ENCRYPTED FILE" in stripped:
        print("strip-docs left encrypted secret material in the output", file=sys.stderr)
        return 1
    if args.output == "-":
        sys.stdout.write(stripped)
    else:
        atomic_write(Path(args.output), stripped)
    if args.counts:
        atomic_write(Path(args.counts), json.dumps(counts))
    return 0


def _cmd_assert_clean(args: argparse.Namespace) -> int:
    text = Path(args.path).read_text()
    problems = []
    if _ENC.search(text) or "BEGIN AGE ENCRYPTED FILE" in text:
        problems.append("encrypted secret material")
    for doc in load_docs(text):
        if kind_of(doc) in SKIP_KINDS:
            _kind, namespace, name, _group = identity(doc)
            problems.append(f"{kind_of(doc)} {namespace}/{name}")
    if problems:
        print("refusing output that still contains: " + ", ".join(problems), file=sys.stderr)
        return 1
    print(f"clean: {args.path}")
    return 0


def _cmd_list_kustomizations(args: argparse.Namespace) -> int:
    for item in list_kustomizations(Path(args.src)):
        print("\t".join([item["namespace"], item["name"], item["path"], item["file"]]))
    return 0


def _cmd_classify(args: argparse.Namespace) -> int:
    text = Path(args.file).read_text() if args.file != "-" else sys.stdin.read()
    return 0 if flux_errors_are_ignorable(text) else 1


def _cmd_created(args: argparse.Namespace) -> int:
    text = Path(args.file).read_text() if args.file != "-" else sys.stdin.read()
    for namespace, name in parse_created_kustomizations(text):
        print(f"{namespace}\t{name}")
    return 0


def _read_optional(path: str | None) -> str:
    if not path:
        return ""
    file = Path(path)
    if not file.is_file():
        return ""
    return file.read_text()


def _load_optional_docs(path: str | None) -> list[dict]:
    text = _read_optional(path)
    if not text.strip():
        return []
    return load_docs(text)


def _cmd_rollout(args: argparse.Namespace) -> int:
    desired = _load_optional_docs(args.desired)
    live = _load_optional_docs(args.live)
    deleted = []
    if args.inventory and args.built and Path(args.inventory).is_file() and Path(args.built).is_file():
        deleted = deleted_workload_keys(
            deleted_from_inventory(_load_inventory(args.inventory), load_docs(Path(args.built).read_text()))
        )
    report = rollout_report(desired, live, deleted)
    if args.output:
        atomic_write(Path(args.output), report)
    else:
        sys.stdout.write(report)
    return 0


def _load_inventory(path: str) -> list[dict]:
    if path.endswith(".json"):
        payload = json.loads(Path(path).read_text())
        if isinstance(payload, dict) and "items" in payload:
            return [item for item in payload["items"] if isinstance(item, dict)]
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        return [payload]
    return load_docs(Path(path).read_text())


def _cmd_deletions(args: argparse.Namespace) -> int:
    deleted = deleted_from_inventory(_load_inventory(args.inventory), load_docs(Path(args.built).read_text()))
    report = format_deletions(deleted)
    if args.output:
        atomic_write(Path(args.output), report)
    else:
        sys.stdout.write(report)
    return 0


def _cmd_filter(args: argparse.Namespace) -> int:
    wanted = {kind for kind in args.kinds.split(",") if kind}
    docs = [doc for doc in load_docs(Path(args.input).read_text()) if kind_of(doc) in wanted]
    atomic_write(Path(args.output), dump_docs(docs))
    print(len(docs))
    return 0


def _cmd_split(args: argparse.Namespace) -> int:
    docs = load_docs(Path(args.input).read_text())
    dest = Path(args.dest)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    size = max(1, args.size)
    count = 0
    for start in range(0, len(docs), size):
        batch = docs[start : start + size]
        count += 1
        atomic_write(dest / f"batch-{count:03d}.yaml", dump_docs(batch))
    print(count)
    return 0


def _dry_run_object(job: tuple[Path, dict], manager: str) -> tuple[str, dict | None, str]:
    path, doc = job
    key = "/".join(live_key(doc))
    stdout = path.with_suffix(".out")
    stderr = path.with_suffix(".err")
    context = os.environ.get("CLUSTER_DIFF_CONTEXT")
    context_args = ["--context", context] if context else []
    command = [
        "kubectl", *context_args, "apply", "--server-side", "--dry-run=server",
        "--force-conflicts", f"--field-manager={manager}", "-o", "json", "-f", str(path),
    ]
    try:
        path.write_text(dump_docs([doc]))
        with stdout.open("w") as out, stderr.open("w") as err:
            result = subprocess.run(command, stdout=out, stderr=err, timeout=60, check=False)
        if result.returncode:
            return key, None, f"exit {result.returncode}"
        output = stdout.read_text().strip()
        if not output:
            return key, None, ""
        merged = json.loads(output)
        meta = merged.get("metadata") if isinstance(merged, dict) else None
        if not isinstance(meta, dict) or not kind_of(merged) or not meta.get("name"):
            return key, None, "expected a Kubernetes object in JSON output"
        return key, merged, ""
    except subprocess.TimeoutExpired:
        return key, None, "timed out after 60 seconds"
    except (OSError, ValueError) as exc:
        return key, None, str(exc)


def _cmd_dry_run_merge(args: argparse.Namespace) -> int:
    docs = flatten_docs(load_docs(Path(args.input).read_text()))
    empty = []
    merged = []
    failures = 0
    with tempfile.TemporaryDirectory(prefix=f"dry-run-{args.manager}-", dir=Path(args.dest).parent) as temp:
        jobs = [(Path(temp) / f"{index:04d}.yaml", doc) for index, doc in enumerate(docs)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = pool.map(partial(_dry_run_object, manager=args.manager), jobs)
            for (path, _), (key, result, error) in zip(jobs, results):
                if error:
                    failures += 1
                    print(f"server-side dry-run apply failed for {key} (field manager {args.manager}, {error}).")
                    stderr = _read_optional(str(path.with_suffix(".err"))).strip()
                    if stderr:
                        with Path(args.errors).open("a") as stream:
                            stream.write(redact_text(stderr) + "\n")
                elif result is None:
                    empty.append(key)
                else:
                    merged.append(result)
    atomic_write(Path(args.dest), dump_docs(merged))
    with Path(args.unchanged).open("a") as stream:
        stream.writelines(f"{key}\n" for key in empty)
    print(
        f"Server-side dry-run ({args.manager}): input={len(docs)} docs, "
        f"merged={len(merged)} docs, empty={len(empty)}, failures={failures}",
        file=sys.stderr,
    )
    if empty:
        print("  Empty output keys (up to 20): " + ", ".join(empty[:20]), file=sys.stderr)
    return 0


def _prefer_merged(source: list[dict], merged: list[dict]) -> list[dict]:
    merged_by_key = {live_key(doc): doc for doc in merged}
    chosen = []
    for doc in source:
        key = live_key(doc)
        merged_doc = merged_by_key.get(key)
        if merged_doc is None:
            chosen.append(doc)
            continue
        labels = ((doc.get("metadata") or {}).get("labels") or {})
        if isinstance(labels, dict) and labels.get("kustomize.toolkit.fluxcd.io/name"):
            meta = merged_doc.setdefault("metadata", {})
            merged_labels = dict(meta.get("labels") or {})
            for name in ("kustomize.toolkit.fluxcd.io/name", "kustomize.toolkit.fluxcd.io/namespace"):
                if name in labels and name not in merged_labels:
                    merged_labels[name] = labels[name]
            if merged_labels:
                meta["labels"] = merged_labels
        chosen.append(merged_doc)
    return chosen


def _load_live(path: str) -> list[dict]:
    """Load live objects from a YAML/JSON file or a directory of kubectl JSON."""
    root = Path(path)
    if not root.exists():
        return []
    docs: list[dict] = []
    files = sorted(root.glob("*.json")) if root.is_dir() else [root]
    for file in files:
        text = file.read_text()
        if not text.strip():
            continue
        if file.suffix == ".json" or text.lstrip().startswith("{"):
            payload = json.loads(text)
            if isinstance(payload, dict) and payload.get("kind") == "List":
                docs.extend(item for item in payload.get("items") or [] if isinstance(item, dict))
            elif isinstance(payload, dict):
                docs.append(payload)
            elif isinstance(payload, list):
                docs.extend(item for item in payload if isinstance(item, dict))
            continue
        docs.extend(flatten_docs(load_docs(text)))
    return docs


def live_key(doc: dict) -> tuple[str, str, str]:
    kind, namespace, name, _group = identity(doc)
    return kind, namespace, name


def _load_cluster_scoped(path: str | None) -> set[tuple[str, str]]:
    # Discovery stores one API group and kind per line, using an empty core group.
    discovered = set()
    for line in _read_optional(path).splitlines():
        group, separator, kind = line.partition("\t")
        if separator and kind:
            discovered.add((group, kind))
    return CLUSTER_SCOPED_KINDS | discovered


def _normalize_namespaces(
    docs: list[dict], cluster_scoped: set[tuple[str, str]]
) -> dict[tuple[str, str, str], tuple[str, str, str]]:
    aliases = {}
    for doc in docs:
        kind, namespace, name, group = identity(doc)
        if (group, kind) in cluster_scoped:
            (doc.get("metadata") or {}).pop("namespace", None)
            if namespace:
                aliases[(kind, namespace, name)] = (kind, "", name)
    return aliases


def _log_diff_inputs(
    source: list[dict], merged: list[dict], live: list[dict], unchanged: set[str]
) -> None:
    source_keys = [live_key(doc) for doc in source]
    merged_keys = [live_key(doc) for doc in merged]
    source_key_set = set(source_keys)
    merged_key_set = set(merged_keys)
    empty = [key for key in source_keys if "/".join(key) in unchanged]
    missing = [key for key in source_keys if key not in merged_key_set and "/".join(key) not in unchanged]
    unmatched = sum(key not in source_key_set for key in merged_keys)
    by_kind = Counter(kind for kind, _, _ in missing)
    print(
        f"Diff inputs: source={len(source)}, merged={len(merged)}, live={len(live)}\n"
        f"  Source with merged counterpart: {sum(key in merged_key_set for key in source_keys)}\n"
        f"  Source reported unchanged (empty dry-run output): {len(empty)}\n"
        f"  Unmatched merged docs: {unmatched}\n"
        "  Source without merged counterpart by kind: "
        + (", ".join(f"{kind}={count}" for kind, count in sorted(by_kind.items())) or "none"),
        file=sys.stderr,
    )
    if missing:
        print("  Source keys without merged counterparts (up to 40):", file=sys.stderr)
        for key in sorted(set(missing))[:40]:
            print(f"    {'/'.join(key)}", file=sys.stderr)

    requested_keys = os.environ.get("CLUSTER_DIFF_DEBUG_KEYS", "").split(",")
    excluded_kinds = SKIP_KINDS | {"ConfigMap"}
    debug_keys = sorted({
        key for key in map(str.strip, requested_keys)
        if key.count("/") == 2 and key.split("/", 1)[0] not in excluded_kinds
    })
    if not debug_keys:
        return

    for label, docs in (("source", source), ("merged", merged), ("live", live)):
        selected = {"/".join(live_key(doc)): doc for doc in docs}
        for key in debug_keys:
            print(f"=== {label} {key} ===", file=sys.stderr)
            doc = selected.get(key)
            if doc is None:
                print("(missing)", file=sys.stderr)
            else:
                clean = copy.deepcopy(doc)
                (clean.get("metadata") or {}).pop("managedFields", None)
                print(dump_docs([clean]), end="", file=sys.stderr)
            print(f"=== end {label} {key} ===", file=sys.stderr)


def _cmd_count_docs(args: argparse.Namespace) -> int:
    try:
        docs = flatten_docs(load_docs(Path(args.input).read_text()))
    except (OSError, yaml.YAMLError):
        print(f"Could not count documents in {args.input}", file=sys.stderr)
        return 1
    print(len(docs))
    return 0


def _cmd_diff_resources(args: argparse.Namespace) -> int:
    import live_comment

    source = flatten_docs(load_docs(Path(args.source).read_text())) if args.source else []
    merged = flatten_docs(load_docs(Path(args.merged).read_text())) if args.merged and Path(args.merged).is_file() else []
    live = _load_live(args.live) if args.live else []
    inventory = _load_inventory(args.inventory) if args.inventory and Path(args.inventory).is_file() else []
    note = _read_optional(args.warning_note).strip()
    if args.helmreleases and Path(args.helmreleases).is_file():
        try:
            live.extend(_load_inventory(args.helmreleases))
        except (OSError, ValueError):
            note = "Could not read the live HelmRelease list. HelmRelease warnings may be incomplete."
    live.extend(inventory)
    cluster_scoped = _load_cluster_scoped(args.cluster_scoped)
    aliases = _normalize_namespaces(source + merged + live, cluster_scoped)
    unchanged_aliases = {"/".join(key): "/".join(value) for key, value in aliases.items()}
    unchanged = set(_read_optional(args.unchanged).splitlines())
    unchanged = {unchanged_aliases.get(key, key) for key in unchanged}
    _log_diff_inputs(source, merged, live, unchanged)
    desired = _prefer_merged(source, merged) if source else merged
    deleted = []
    if args.inventory and args.built and Path(args.inventory).is_file() and Path(args.built).is_file():
        deleted = deleted_from_inventory(
            inventory,
            flatten_docs(load_docs(Path(args.built).read_text())),
            cluster_scoped,
        )
    owners = {}
    if args.owners and Path(args.owners).is_file():
        owners = live_comment.parse_owners(Path(args.owners).read_text())
        owners = {aliases.get(key, key): owner for key, owner in owners.items()}
    records = live_comment.collect_changes(desired, live, deleted, owners, unchanged=unchanged)
    if note:
        # A missing HelmRelease list can make existing releases look newly created.
        records = [item for item in records if (item["kind"], item["action"]) != ("HelmRelease", "created")]
    if args.warnings:
        warnings = live_comment.collect_warnings(records, source or desired, live, owners)
        if note:
            warnings["note"] = redact_text(note)
        atomic_write(Path(args.warnings), json.dumps(warnings, indent=2))
    if args.capacity_changes:
        from capacity import PROJECTED_KINDS

        before = {live_key(doc): doc for doc in live if doc.get("kind") in PROJECTED_KINDS}
        after = {live_key(doc): doc for doc in desired if doc.get("kind") in PROJECTED_KINDS}
        capacity_changes = []
        for item in records:
            key = (item["kind"], item["namespace"], item["name"])
            if key[0] not in PROJECTED_KINDS:
                continue
            current, wanted = before.get(key), after.get(key)
            if wanted or current:
                capacity_changes.append({
                    "current": current,
                    "desired": wanted,
                    "rollout": item["will_roll"] == "WILL ROLL",
                })
        atomic_write(Path(args.capacity_changes), json.dumps(capacity_changes))
    atomic_write(Path(args.output), json.dumps(records, indent=2))
    print(len(records))
    return 0


def _cmd_list_helmreleases(args: argparse.Namespace) -> int:
    for item in list_helmreleases(Path(args.src)):
        print(f"{item['namespace']}\t{item['name']}")
    return 0


def _cmd_append_owned(args: argparse.Namespace) -> int:
    docs = load_docs(Path(args.input).read_text())
    with Path(args.yaml_out).open("a") as handle:
        handle.write(dump_docs(docs))
    with Path(args.owners_out).open("a") as handle:
        for doc in docs:
            kind, namespace, name, _group = identity(doc)
            handle.write(f"{kind}\t{namespace}\t{name}\t{args.owner}\n")
    print(len(docs))
    return 0


def _deleted_as_docs(items: list[dict]) -> list[dict]:
    docs = []
    for item in items:
        if not isinstance(item, dict):
            continue
        group = item.get("group") or ""
        version = item.get("version") or "v1"
        api = f"{group}/{version}" if group else version
        docs.append(
            {
                "apiVersion": api,
                "kind": item.get("kind") or "",
                "metadata": {"name": item.get("name"), "namespace": item.get("namespace")},
            }
        )
    return docs


def _cmd_list_fetch(args: argparse.Namespace) -> int:
    docs = []
    cluster_scoped = _load_cluster_scoped(args.cluster_scoped)
    if args.input and Path(args.input).is_file():
        docs.extend(flatten_docs(load_docs(Path(args.input).read_text())))
    if args.inventory and args.built and Path(args.inventory).is_file() and Path(args.built).is_file():
        docs.extend(
            _deleted_as_docs(
                deleted_from_inventory(
                    _load_inventory(args.inventory),
                    flatten_docs(load_docs(Path(args.built).read_text())),
                    cluster_scoped,
                )
            )
        )
    for resource, namespaced in fetch_targets(docs, cluster_scoped):
        print(f"{resource}\t{namespaced}")
    return 0



_REQUIRED_CAPACITY = ("nodes", "pods", "persistentvolumeclaims")
_CAPACITY_LABELS = {
    "nodes": "nodes",
    "pods": "pods",
    "persistentvolumeclaims": "persistent volume claims",
}


def _capacity_error_files(directory: str | None) -> dict[str, str]:
    errors: dict[str, str] = {}
    if not directory:
        return errors
    path = Path(directory)
    if not path.is_dir():
        return errors
    for err in path.glob("*.err"):
        text = err.read_text()
        if text.strip():
            errors[err.stem] = text
    return errors


def _mentions(text: str, *needles: str) -> bool:
    lowered = text.lower()
    return any(needle in lowered for needle in needles)


def _join_labels(names: list[str]) -> str:
    labels = [_CAPACITY_LABELS.get(name, name) for name in names]
    if len(labels) <= 2:
        return " and ".join(labels)
    return ", ".join(labels[:-1]) + ", and " + labels[-1]


def with_rbac_hint(message: str) -> str:
    """Append the optional site-specific RBAC hint after a generic Forbidden message."""
    hint = os.environ.get("CLUSTER_DIFF_RBAC_HINT", "").strip()
    if not hint:
        return message
    return f"{message} {hint}"


def api_server_label() -> str:
    """API server URL from the kubeconfig, already exported by the runner script."""
    return os.environ.get("CLUSTER_DIFF_API", "").strip() or "the configured endpoint"


def capacity_unavailable_message(
    *,
    capacity_dir: str | None = None,
    capacity_changes: str | None = None,
    failure: str = "",
    snapshot_keys: set[str] | None = None,
    error: BaseException | None = None,
) -> str:
    """Explain why capacity could not be computed. Only mention RBAC on Forbidden."""
    import capacity

    if error is not None:
        return (
            "Capacity and fit could not be computed because projection failed: "
            f"{error}."
        )
    failure = failure or ""
    snapshot_keys = snapshot_keys or set()
    errors = _capacity_error_files(capacity_dir)
    required_errors = {name: errors[name] for name in _REQUIRED_CAPACITY if name in errors}

    forbidden = [name for name, text in required_errors.items() if _mentions(text, "forbidden")]
    if not forbidden and _mentions(failure, "forbidden"):
        forbidden = [name for name in _REQUIRED_CAPACITY if name not in snapshot_keys]
    if forbidden:
        if "nodes" in forbidden or "pods" in forbidden:
            return with_rbac_hint(capacity.UNAVAILABLE)
        return with_rbac_hint(capacity.UNAVAILABLE_CLAIMS)

    timeouts = [
        name
        for name, text in required_errors.items()
        if _mentions(text, "timeout", "timed out", "deadline exceeded")
    ]
    if not timeouts and _mentions(failure, "timeout", "timed out", "deadline exceeded"):
        timeouts = [name for name in _REQUIRED_CAPACITY if name not in snapshot_keys] or ["cluster resources"]
    if timeouts:
        return (
            "Capacity and fit could not be computed because listing "
            f"{_join_labels(timeouts)} timed out."
        )

    changes_missing = not capacity_changes or not Path(capacity_changes).is_file()
    if changes_missing:
        if failure.strip():
            return (
                "Capacity and fit could not be computed because the live cluster "
                "diff failed and capacity-changes.json was not produced."
            )
        return (
            "Capacity and fit could not be computed because capacity-changes.json "
            "was not produced."
        )

    if "persistentvolumeclaims" not in snapshot_keys and {"nodes", "pods"} <= snapshot_keys:
        return (
            "Capacity and fit could not be computed because the snapshot of "
            "persistent volume claims was not available."
        )
    if "nodes" not in snapshot_keys or "pods" not in snapshot_keys:
        return (
            "Capacity and fit could not be computed because the snapshot of "
            "nodes and pods was not available."
        )
    return "Capacity and fit could not be computed because the capacity snapshot was incomplete."


def _cmd_comment(args: argparse.Namespace) -> int:
    import capacity
    import live_comment

    skipped = {"secrets": 0, "rbac": 0, "policies": 0}
    if args.skipped and Path(args.skipped).is_file():
        skipped.update(json.loads(Path(args.skipped).read_text()))
    records = []
    if args.changes and Path(args.changes).is_file():
        records = json.loads(Path(args.changes).read_text())
    projection = None
    snapshot: dict = {}
    error = None
    if args.capacity_dir:
        directory = Path(args.capacity_dir)
        snapshot = {
            resource: _load_live(str(path))
            for resource in (
                "nodes", "pods", "persistentvolumeclaims", "persistentvolumes", "storageclasses",
                "csistoragecapacities", "jobs",
            )
            if (path := directory / f"{resource}.json").is_file()
        }
        if (
            args.capacity_changes
            and Path(args.capacity_changes).is_file()
            and {"nodes", "pods", "persistentvolumeclaims"} <= snapshot.keys()
        ):
            try:
                projection = capacity.project(snapshot, _load_live(args.capacity_changes))
            except Exception as exc:
                error = exc
    capacity_unavailable = capacity_unavailable_message(
        capacity_dir=args.capacity_dir,
        capacity_changes=args.capacity_changes,
        failure=_read_optional(args.failure),
        snapshot_keys=set(snapshot),
        error=error,
    )
    posted, full = live_comment.render_resource_comment(
        records,
        sha=args.sha or "unknown",
        run_url=args.run_url or "",
        failure=_read_optional(args.failure),
        skipped=skipped,
        warnings=json.loads(_read_optional(args.warnings) or "{}"),
        projection=projection,
        capacity_unavailable=capacity_unavailable,
        diff_produced=bool(args.changes and Path(args.changes).is_file()),
        api_server=api_server_label(),
    )
    if _ENC.search(posted) or "BEGIN AGE ENCRYPTED FILE" in posted:
        print("comment still contains encrypted secret material", file=sys.stderr)
        return 1
    atomic_write(Path(args.output), posted)
    if args.full:
        atomic_write(Path(args.full), full)
    if args.capacity_dir and projection is None:
        _log_capacity_failure(capacity_unavailable)
        return 1
    fail_on_no_fit = os.environ.get("CLUSTER_DIFF_FAIL_ON_NO_FIT", "").strip().lower() in {"1", "true", "yes"}
    if fail_on_no_fit and projection is not None and projection.verdict == capacity.NO_FIT:
        message = "Workloads the PR changes do not fit, and CLUSTER_DIFF_FAIL_ON_NO_FIT is set."
        _log_capacity_failure(message)
        return 1
    return 0


def _log_capacity_failure(message: str) -> None:
    print(message, file=sys.stderr)
    print(f"::error::{message.replace(chr(10), ' ')}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sanitize = sub.add_parser("sanitize")
    sanitize.add_argument("--src", required=True)
    sanitize.add_argument("--dst", required=True)
    sanitize.add_argument("--counts")
    sanitize.set_defaults(func=_cmd_sanitize)

    strip = sub.add_parser("strip-docs")
    strip.add_argument("--input", required=True)
    strip.add_argument("--output", required=True)
    strip.add_argument("--counts")
    strip.set_defaults(func=_cmd_strip_docs)

    clean = sub.add_parser("assert-clean")
    clean.add_argument("path")
    clean.set_defaults(func=_cmd_assert_clean)

    listing = sub.add_parser("list-kustomizations")
    listing.add_argument("--src", required=True)
    listing.set_defaults(func=_cmd_list_kustomizations)

    classify = sub.add_parser("classify-flux-error")
    classify.add_argument("--file", required=True)
    classify.set_defaults(func=_cmd_classify)

    created = sub.add_parser("created-kustomizations")
    created.add_argument("--file", required=True)
    created.set_defaults(func=_cmd_created)

    rollout = sub.add_parser("rollout")
    rollout.add_argument("--desired", required=True)
    rollout.add_argument("--live", required=True)
    rollout.add_argument("--inventory")
    rollout.add_argument("--built")
    rollout.add_argument("--output")
    rollout.set_defaults(func=_cmd_rollout)

    filter_kinds = sub.add_parser("filter-kinds")
    filter_kinds.add_argument("--input", required=True)
    filter_kinds.add_argument("--output", required=True)
    filter_kinds.add_argument("--kinds", required=True)
    filter_kinds.set_defaults(func=_cmd_filter)

    split = sub.add_parser("split-batches")
    split.add_argument("--input", required=True)
    split.add_argument("--dest", required=True)
    split.add_argument("--size", type=int, default=20)
    split.set_defaults(func=_cmd_split)

    dry_run = sub.add_parser("dry-run-merge")
    for option in ("input", "manager", "dest", "unchanged", "errors"):
        dry_run.add_argument(f"--{option}", required=True)
    dry_run.set_defaults(func=_cmd_dry_run_merge)

    count_docs = sub.add_parser("count-docs")
    count_docs.add_argument("--input", required=True)
    count_docs.set_defaults(func=_cmd_count_docs)

    deletions = sub.add_parser("deletions")
    deletions.add_argument("--inventory", required=True)
    deletions.add_argument("--built", required=True)
    deletions.add_argument("--output")
    deletions.set_defaults(func=_cmd_deletions)

    diff_resources = sub.add_parser("diff-resources")
    diff_resources.add_argument("--source", required=True)
    diff_resources.add_argument("--merged")
    diff_resources.add_argument("--live")
    diff_resources.add_argument("--inventory")
    diff_resources.add_argument("--built")
    diff_resources.add_argument("--owners")
    diff_resources.add_argument("--cluster-scoped")
    diff_resources.add_argument("--unchanged")
    diff_resources.add_argument("--helmreleases")
    diff_resources.add_argument("--warnings")
    diff_resources.add_argument("--warning-note")
    diff_resources.add_argument("--capacity-changes")
    diff_resources.add_argument("--output", required=True)
    diff_resources.set_defaults(func=_cmd_diff_resources)

    helmreleases = sub.add_parser("list-helmreleases")
    helmreleases.add_argument("--src", required=True)
    helmreleases.set_defaults(func=_cmd_list_helmreleases)

    append_owned = sub.add_parser("append-owned")
    append_owned.add_argument("--input", required=True)
    append_owned.add_argument("--owner", required=True)
    append_owned.add_argument("--yaml-out", required=True)
    append_owned.add_argument("--owners-out", required=True)
    append_owned.set_defaults(func=_cmd_append_owned)

    fetch = sub.add_parser("list-fetch")
    fetch.add_argument("--input")
    fetch.add_argument("--inventory")
    fetch.add_argument("--built")
    fetch.add_argument("--cluster-scoped")
    fetch.set_defaults(func=_cmd_list_fetch)

    comment = sub.add_parser("comment")
    comment.add_argument("--changes")
    comment.add_argument("--warnings")
    comment.add_argument("--skipped")
    comment.add_argument("--failure")
    comment.add_argument("--sha", default="unknown")
    comment.add_argument("--run-url", default="")
    comment.add_argument("--capacity-dir")
    comment.add_argument("--capacity-changes")
    comment.add_argument("--output", required=True)
    comment.add_argument("--full")
    comment.set_defaults(func=_cmd_comment)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
