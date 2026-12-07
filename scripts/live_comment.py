#!/usr/bin/env python3
"""Collect live-cluster diffs and render the PR comment and artifact."""

from __future__ import annotations

import copy
import difflib
import re
from decimal import Decimal
from typing import Any

import yaml

import capacity
import cluster_diff

WORKLOAD_KINDS = cluster_diff.WORKLOAD_KINDS
ACTION_ORDER = {"created": 0, "changed": 1, "deleted": 2}
ACTION_EMOJI = {"created": "🟢", "changed": "🟡", "deleted": "🔴"}
POSTED_TABLE_CAP = 50
POSTED_NAME_CAP = 5
_LIST_FAILURE = re.compile(
    r"Could not list ([^\s:]+)|Could not read capacity input ([^\s:]+)",
    re.I,
)
_MISSING = object()
_CHECKSUM_KEY = re.compile(r"checksum|config.?hash|config.?sum", re.I)

_METADATA_DROP = {
    "managedFields",
    "resourceVersion",
    "uid",
    "generation",
    "creationTimestamp",
    "selfLink",
}
_ANNOTATION_DROP = {
    "kubectl.kubernetes.io/last-applied-configuration",
    "deployment.kubernetes.io/revision",
    "deprecated.daemonset.template.generation",
}
_ANNOTATION_PREFIXES = (
    "meta.helm.sh/",
    "helm.sh/",
    "objectset.rio.cattle.io/",
)
_LABEL_PREFIXES = ("objectset.rio.cattle.io/",)
_CONTAINER_DEFAULTS = {
    "terminationMessagePath": "/dev/termination-log",
    "terminationMessagePolicy": "File",
    "imagePullPolicy": "IfNotPresent",
}
_PROBE_DEFAULTS = {
    "failureThreshold": 3,
    "periodSeconds": 10,
    "successThreshold": 1,
    "timeoutSeconds": 1,
}
_HTTP_DEFAULTS = {"scheme": "HTTP"}
_STS_DEFAULTS = {"podManagementPolicy": "OrderedReady"}
_STS_RETENTION = {"whenDeleted": "Retain", "whenScaled": "Retain"}
_STS_UPDATE = {"rollingUpdate": {"partition": 0}, "type": "RollingUpdate"}
_CSI_FALSE = ("podInfoOnMount", "requiresRepublish", "seLinuxMount", "storageCapacity")
_POD_DEFAULTS = {
    "restartPolicy": "Always",
    "terminationGracePeriodSeconds": 30,
    "dnsPolicy": "ClusterFirst",
    "schedulerName": "default-scheduler",
}
_WORKLOAD_SPEC_DEFAULTS = {
    "revisionHistoryLimit": 10,
    "progressDeadlineSeconds": 600,
    "replicas": 1,
}
_SERVICE_ASSIGNED = ("clusterIP", "clusterIPs", "ipFamilies")


def _meta(doc: dict) -> dict:
    meta = doc.get("metadata")
    if not isinstance(meta, dict):
        meta = {}
        doc["metadata"] = meta
    return meta


def _strip_metadata(meta: dict) -> None:
    for key in _METADATA_DROP:
        meta.pop(key, None)
    annotations = meta.get("annotations")
    if isinstance(annotations, dict):
        for key in list(annotations):
            if (
                key in _ANNOTATION_DROP
                or str(key).startswith(_ANNOTATION_PREFIXES)
                or _CHECKSUM_KEY.search(str(key))
            ):
                annotations.pop(key, None)
        if not annotations:
            meta.pop("annotations", None)
    labels = meta.get("labels")
    if isinstance(labels, dict):
        for key in list(labels):
            if str(key).startswith(_LABEL_PREFIXES):
                labels.pop(key, None)
        if not labels:
            meta.pop("labels", None)


def _strip_pod_template(template: dict) -> None:
    if not isinstance(template, dict):
        return
    meta = template.get("metadata")
    if isinstance(meta, dict):
        _strip_metadata(meta)
        if not meta:
            template.pop("metadata", None)


def clean_object(doc: dict | None) -> dict:
    """Drop status, bookkeeping, and checksum annotations from a display copy."""
    if not isinstance(doc, dict):
        return {}
    data = copy.deepcopy(doc)
    data.pop("status", None)
    _strip_metadata(_meta(data))
    spec = data.get("spec")
    if isinstance(spec, dict):
        template = spec.get("template")
        if isinstance(template, dict):
            _strip_pod_template(template)
    return data


def _drop_defaults(present: dict, other: dict, defaults: dict) -> None:
    if not isinstance(present, dict):
        return
    other = other if isinstance(other, dict) else {}
    for key, default in defaults.items():
        if key in present and key not in other and present[key] == default:
            present.pop(key, None)


def _containers(spec: dict) -> list:
    if not isinstance(spec, dict):
        return []
    found = []
    for key in ("containers", "initContainers", "ephemeralContainers"):
        value = spec.get(key)
        if isinstance(value, list):
            found.append((key, value))
    return found


def _helm_hook(doc: dict | None) -> bool:
    if not isinstance(doc, dict):
        return False
    annotations = (doc.get("metadata") or {}).get("annotations") or {}
    if not isinstance(annotations, dict):
        return False
    return any(str(key).startswith("helm.sh/hook") for key in annotations)


def _align_probe(present: Any, other: Any) -> None:
    if not isinstance(present, dict):
        return
    other = other if isinstance(other, dict) else {}
    _drop_defaults(present, other, _PROBE_DEFAULTS)
    http = present.get("httpGet")
    if isinstance(http, dict):
        other_http = other.get("httpGet") if isinstance(other.get("httpGet"), dict) else {}
        _drop_defaults(http, other_http, _HTTP_DEFAULTS)


def _by_name(items: Any) -> dict:
    found = {}
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and item.get("name"):
                found[item["name"]] = item
    return found


def _align_ports(present: Any, other: Any) -> None:
    if not isinstance(present, list):
        return
    others = _by_name(other)
    for port in present:
        if not isinstance(port, dict) or port.get("protocol") != "TCP":
            continue
        match = others.get(port.get("name"), {})
        if "protocol" not in match:
            port.pop("protocol", None)


def _align_env(present: Any, other: Any) -> None:
    if not isinstance(present, list):
        return
    others = _by_name(other)
    for env in present:
        if not isinstance(env, dict):
            continue
        match = others.get(env.get("name"), {})
        value_from = env.get("valueFrom") if isinstance(env.get("valueFrom"), dict) else {}
        other_from = match.get("valueFrom") if isinstance(match.get("valueFrom"), dict) else {}
        field = value_from.get("fieldRef")
        if isinstance(field, dict) and field.get("apiVersion") == "v1":
            other_field = other_from.get("fieldRef") if isinstance(other_from.get("fieldRef"), dict) else {}
            if "apiVersion" not in other_field:
                field.pop("apiVersion", None)
        resource = value_from.get("resourceFieldRef")
        if isinstance(resource, dict) and str(resource.get("divisor")) in {"0", "1"}:
            other_resource = (
                other_from.get("resourceFieldRef")
                if isinstance(other_from.get("resourceFieldRef"), dict)
                else {}
            )
            if "divisor" not in other_resource:
                resource.pop("divisor", None)


def _align_volumes(present: Any, other: Any) -> None:
    if not isinstance(present, list):
        return
    others = _by_name(other)
    for volume in present:
        if not isinstance(volume, dict):
            continue
        match = others.get(volume.get("name"), {})
        for key in ("configMap", "secret", "projected"):
            source = volume.get(key)
            other_source = match.get(key) if isinstance(match.get(key), dict) else {}
            if isinstance(source, dict) and source.get("defaultMode") == 420 and "defaultMode" not in other_source:
                source.pop("defaultMode", None)


def _align_pod(present_spec: dict, other_spec: dict) -> None:
    if not isinstance(present_spec, dict):
        return
    other_spec = other_spec if isinstance(other_spec, dict) else {}
    _drop_defaults(present_spec, other_spec, _POD_DEFAULTS)
    present_sets = {key: value for key, value in _containers(present_spec)}
    other_sets = {key: value for key, value in _containers(other_spec)}
    for key, containers in present_sets.items():
        others = other_sets.get(key) or []
        by_name = {}
        for item in others:
            if isinstance(item, dict) and item.get("name"):
                by_name[item["name"]] = item
        for container in containers:
            if not isinstance(container, dict):
                continue
            other = by_name.get(container.get("name"), {})
            _drop_defaults(container, other, _CONTAINER_DEFAULTS)
            _align_ports(container.get("ports"), other.get("ports"))
            _align_env(container.get("env"), other.get("env"))
            for probe in ("livenessProbe", "readinessProbe", "startupProbe"):
                _align_probe(container.get(probe), other.get(probe))
    _align_volumes(present_spec.get("volumes"), other_spec.get("volumes"))
    account = present_spec.get("serviceAccount")
    if account and account == present_spec.get("serviceAccountName") and "serviceAccount" not in other_spec:
        present_spec.pop("serviceAccount", None)


def _align_service(present: dict, other: dict) -> None:
    present_spec = present.get("spec") if isinstance(present.get("spec"), dict) else None
    other_spec = other.get("spec") if isinstance(other.get("spec"), dict) else {}
    if present_spec is None:
        return
    if "clusterIP" not in other_spec:
        for key in _SERVICE_ASSIGNED:
            present_spec.pop(key, None)
    other_ports = other_spec.get("ports") if isinstance(other_spec.get("ports"), list) else []
    present_ports = present_spec.get("ports") if isinstance(present_spec.get("ports"), list) else []
    other_by_name = {
        item.get("name") or item.get("port"): item
        for item in other_ports
        if isinstance(item, dict)
    }
    for port in present_ports:
        if not isinstance(port, dict):
            continue
        match = other_by_name.get(port.get("name") or port.get("port"), {})
        if "nodePort" not in match:
            port.pop("nodePort", None)


def _align_strategy(present_spec: dict, other_spec: dict) -> None:
    if not isinstance(present_spec, dict):
        return
    other_spec = other_spec if isinstance(other_spec, dict) else {}
    if "strategy" in present_spec and "strategy" not in other_spec:
        strategy = present_spec.get("strategy")
        if isinstance(strategy, dict) and strategy.get("type", "RollingUpdate") == "RollingUpdate":
            present_spec.pop("strategy", None)


def prepare_pair(live: dict | None, desired: dict | None) -> tuple[dict, dict]:
    """Return display copies with noise and one-sided server defaults removed."""
    left = clean_object(live)
    right = clean_object(desired)
    _drop_defaults(
        left.get("spec") if isinstance(left.get("spec"), dict) else {},
        right.get("spec") if isinstance(right.get("spec"), dict) else {},
        _WORKLOAD_SPEC_DEFAULTS,
    )
    _drop_defaults(
        right.get("spec") if isinstance(right.get("spec"), dict) else {},
        left.get("spec") if isinstance(left.get("spec"), dict) else {},
        _WORKLOAD_SPEC_DEFAULTS,
    )
    for present, other in ((left, right), (right, left)):
        spec = present.get("spec") if isinstance(present.get("spec"), dict) else {}
        other_spec = other.get("spec") if isinstance(other.get("spec"), dict) else {}
        template = spec.get("template") if isinstance(spec.get("template"), dict) else {}
        other_template = other_spec.get("template") if isinstance(other_spec.get("template"), dict) else {}
        _align_pod(
            template.get("spec") if isinstance(template.get("spec"), dict) else {},
            other_template.get("spec") if isinstance(other_template.get("spec"), dict) else {},
        )
        _align_strategy(spec, other_spec)
        _align_workload(present, other)
        if present.get("kind") == "Service":
            _align_service(present, other)
        _align_managed_by(present, other)
        _align_quantities(present, other)
    return _prune_empty(left), _prune_empty(right)


def _align_workload(present: dict, other: dict) -> None:
    spec = present.get("spec") if isinstance(present.get("spec"), dict) else None
    if spec is None:
        return
    other_spec = other.get("spec") if isinstance(other.get("spec"), dict) else {}
    kind = present.get("kind")
    if kind == "StatefulSet":
        _drop_defaults(spec, other_spec, _STS_DEFAULTS)
        retention = spec.get("persistentVolumeClaimRetentionPolicy")
        if retention == _STS_RETENTION and "persistentVolumeClaimRetentionPolicy" not in other_spec:
            spec.pop("persistentVolumeClaimRetentionPolicy", None)
        update = spec.get("updateStrategy")
        if update == _STS_UPDATE and "updateStrategy" not in other_spec:
            spec.pop("updateStrategy", None)
    if kind == "DaemonSet":
        update = spec.get("updateStrategy")
        default = {"rollingUpdate": {"maxUnavailable": 1}, "type": "RollingUpdate"}
        if update == default and "updateStrategy" not in other_spec:
            spec.pop("updateStrategy", None)
    if kind == "CSIDriver":
        for key in _CSI_FALSE:
            if spec.get(key) is False and key not in other_spec:
                spec.pop(key, None)


def _align_managed_by(present: dict, other: dict) -> None:
    labels = (present.get("metadata") or {}).get("labels")
    if not isinstance(labels, dict):
        return
    if labels.get("app.kubernetes.io/managed-by") != "Helm":
        return
    other_labels = (other.get("metadata") or {}).get("labels") if isinstance(other.get("metadata"), dict) else {}
    if not isinstance(other_labels, dict) or "app.kubernetes.io/managed-by" not in other_labels:
        labels.pop("app.kubernetes.io/managed-by", None)


_QUANTITY = re.compile(r"^([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))([eEinumkKMGTP]|[KMGTPE]i)?$")
_DECIMAL_NANO = {
    "": 10**9,
    "n": 1,
    "u": 10**3,
    "m": 10**6,
    "k": 10**12,
    "M": 10**15,
    "G": 10**18,
    "T": 10**21,
    "P": 10**24,
}
_BINARY = {"Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4, "Pi": 1024**5, "Ei": 1024**6}


def _quantity(value: Any) -> tuple[str, Decimal] | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return ("decimal", Decimal(str(value)) * Decimal(_DECIMAL_NANO[""]))
    if not isinstance(value, str):
        return None
    match = _QUANTITY.fullmatch(value.strip())
    if not match:
        return None
    number = Decimal(match.group(1))
    suffix = match.group(2) or ""
    if suffix in _BINARY:
        return ("binary", number * Decimal(_BINARY[suffix]))
    if suffix in _DECIMAL_NANO:
        return ("decimal", number * Decimal(_DECIMAL_NANO[suffix]))
    return None


def _same_scalar(left: Any, right: Any) -> bool:
    if isinstance(left, str) and isinstance(right, (int, float)) and not isinstance(right, bool):
        return left.strip() == str(right)
    if isinstance(right, str) and isinstance(left, (int, float)) and not isinstance(left, bool):
        return right.strip() == str(left)
    first = _quantity(left)
    second = _quantity(right)
    return first is not None and first == second


def _align_quantities(present: Any, other: Any) -> None:
    """Rewrite equivalent resource quantities so ``1`` and ``1000m`` are quiet."""
    if isinstance(present, dict) and isinstance(other, dict):
        for key, value in list(present.items()):
            if key not in other:
                continue
            if _same_scalar(value, other[key]):
                present[key] = other[key]
            else:
                _align_quantities(value, other[key])
        return
    if isinstance(present, list) and isinstance(other, list):
        if _named_list(present) and _named_list(other):
            others = {item["name"]: item for item in other}
            for item in present:
                match = others.get(item.get("name"))
                if match is not None:
                    _align_quantities(item, match)
            return
        if len(present) == len(other):
            for item, match in zip(present, other):
                _align_quantities(item, match)


def _prune_empty(value: Any) -> Any:
    if isinstance(value, dict):
        pruned = {key: _prune_empty(item) for key, item in value.items()}
        return {
            key: item
            for key, item in pruned.items()
            if item not in ({}, [], None, "")
        }
    if isinstance(value, list):
        return [_prune_empty(item) for item in value]
    return value


def _named_list(value: Any) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(item, dict) and item.get("name") for item in value)
    )


def changed_paths(left: Any, right: Any, prefix: str = "") -> list[str]:
    if left == right:
        return []
    if isinstance(left, dict) and isinstance(right, dict):
        paths: list[str] = []
        for key in sorted(set(left) | set(right), key=str):
            child = f"{prefix}.{key}" if prefix else str(key)
            paths.extend(changed_paths(left.get(key, _MISSING), right.get(key, _MISSING), child))
        return paths
    if isinstance(left, list) and isinstance(right, list):
        if _named_list(left) and _named_list(right):
            left_map = {item["name"]: item for item in left}
            right_map = {item["name"]: item for item in right}
            paths = []
            for name in sorted(set(left_map) | set(right_map), key=str):
                child = f"{prefix}[{name}]"
                paths.extend(changed_paths(left_map.get(name, _MISSING), right_map.get(name, _MISSING), child))
            return paths
        if len(left) == len(right):
            paths = []
            for index, (item, other) in enumerate(zip(left, right)):
                paths.extend(changed_paths(item, other, f"{prefix}[{index}]"))
            return paths
    if left is _MISSING or right is _MISSING or left != right:
        return [prefix or "$"]
    return []


def unified_diff(live: dict, desired: dict, label: str) -> str:
    before = [] if not live else yaml.safe_dump(live, sort_keys=True).splitlines(keepends=True)
    after = [] if not desired else yaml.safe_dump(desired, sort_keys=True).splitlines(keepends=True)
    text = "".join(
        difflib.unified_diff(
            before,
            after,
            fromfile=f"a/{label}",
            tofile=f"b/{label}",
        )
    )
    return text or "(no remaining diff after stripping server noise)\n"


def _doc_key(doc: dict) -> tuple[str, str, str]:
    kind, namespace, name, _group = cluster_diff.identity(doc)
    return kind, namespace, name


def _owner_from_labels(doc: dict) -> str:
    labels = (_meta(doc).get("labels") or {}) if isinstance(doc, dict) else {}
    if not isinstance(labels, dict):
        return ""
    name = labels.get("kustomize.toolkit.fluxcd.io/name")
    namespace = labels.get("kustomize.toolkit.fluxcd.io/namespace") or "flux-system"
    if name:
        return f"Kustomization/{namespace}/{name}"
    return ""


def _checksum_changed(live: dict | None, desired: dict | None) -> bool:
    def values(doc: dict | None) -> dict:
        if not isinstance(doc, dict):
            return {}
        template = ((doc.get("spec") or {}).get("template") or {})
        annotations = ((template.get("metadata") or {}).get("annotations") or {})
        if not isinstance(annotations, dict):
            return {}
        return {key: value for key, value in annotations.items() if _CHECKSUM_KEY.search(str(key))}

    return values(live) != values(desired)


def _template(doc: dict) -> Any:
    spec = doc.get("spec")
    if not isinstance(spec, dict):
        return None
    return spec.get("template")


def _will_roll(kind: str, action: str, live: dict | None, desired: dict | None) -> str:
    if kind not in WORKLOAD_KINDS:
        return ""
    if action == "deleted":
        return "no"
    if action == "created":
        return "WILL ROLL"
    if _checksum_changed(live, desired):
        return "WILL ROLL"
    display_live, display_desired = prepare_pair(live, desired)
    if _template(display_live) != _template(display_desired):
        return "WILL ROLL"
    return "no"


def _hint(action: str, paths: list[str], checksum: bool) -> str:
    if action == "created":
        return "created"
    if action == "deleted":
        return "deleted"
    shown = list(paths[:3])
    extra = max(0, len(paths) - len(shown))
    if checksum and not any("checksum" in path for path in shown):
        if len(shown) < 3:
            shown.append("checksum annotation")
        else:
            extra += 1
    if not shown and checksum:
        shown.append("checksum annotation")
    text = ", ".join(shown)
    if extra:
        text = f"{text} +{extra}"
    return text or "metadata"


def _resource_label(kind: str, namespace: str, name: str) -> str:
    if namespace:
        return f"{namespace}/{name}"
    return name


def collect_changes(
    desired_docs: list[dict],
    live_docs: list[dict],
    deleted: list[dict] | None = None,
    owners: dict[tuple[str, str, str], str] | None = None,
    *,
    unchanged: set[str] | None = None,
) -> list[dict]:
    """Build one record per created, changed, or deleted resource."""
    owners = owners or {}
    unchanged = unchanged or set()
    desired = {_doc_key(doc): doc for doc in desired_docs if doc.get("kind") not in cluster_diff.SKIP_KINDS}
    live = {_doc_key(doc): doc for doc in live_docs if doc.get("kind") not in cluster_diff.SKIP_KINDS}
    records = []

    for key, doc in desired.items():
        if "/".join(key) in unchanged:
            continue
        kind, namespace, name = key
        current = live.get(key)
        if _helm_hook(doc) or _helm_hook(current):
            continue
        action = "created" if current is None else "changed"
        display_live, display_desired = prepare_pair(current, doc)
        if action == "changed" and display_live == display_desired and not _checksum_changed(current, doc):
            if _will_roll(kind, action, current, doc) != "WILL ROLL":
                continue
        paths = changed_paths(display_live, display_desired) if action == "changed" else []
        owner = owners.get(key) or _owner_from_labels(doc) or _owner_from_labels(current or {}) or "unknown"
        label = _resource_label(kind, namespace, name)
        records.append(
            {
                "action": action,
                "emoji": ACTION_EMOJI[action],
                "kind": kind,
                "namespace": namespace,
                "name": name,
                "resource": label,
                "owner": owner,
                "will_roll": _will_roll(kind, action, current, doc),
                "hint": _hint(action, paths, _checksum_changed(current, doc)),
                "diff": unified_diff(display_live if action == "changed" else {}, display_desired, f"{kind}/{label}"),
            }
        )

    for item in deleted or []:
        kind = item["kind"]
        if kind in cluster_diff.SKIP_KINDS:
            continue
        namespace = item.get("namespace") or ""
        name = item["name"]
        key = (kind, namespace, name)
        if key in desired:
            continue
        current = live.get(key)
        display_live, _display_desired = prepare_pair(current, None)
        owner = item.get("owner") or ""
        if not owner and item.get("kustomization"):
            ks_ns, _, ks_name = item["kustomization"].partition("/")
            owner = f"Kustomization/{ks_ns}/{ks_name}" if ks_name else f"Kustomization/{item['kustomization']}"
        label = _resource_label(kind, namespace, name)
        records.append(
            {
                "action": "deleted",
                "emoji": ACTION_EMOJI["deleted"],
                "kind": kind,
                "namespace": namespace,
                "name": name,
                "resource": label,
                "owner": owner or "unknown",
                "will_roll": _will_roll(kind, "deleted", current, None),
                "hint": "deleted",
                "diff": unified_diff(display_live, {}, f"{kind}/{label}"),
            }
        )

    records.sort(key=lambda item: (ACTION_ORDER[item["action"]], item["kind"], item["namespace"], item["name"]))
    return records


def collect_warnings(
    records: list[dict],
    source: list[dict],
    live: list[dict],
    owners: dict[tuple[str, str, str], str],
) -> dict:
    reconcile_key = "kustomize.toolkit.fluxcd.io/reconcile"
    suspended = {
        "/".join(_doc_key(doc))
        for doc in live
        if doc.get("kind") in {"Kustomization", "HelmRelease"}
        and (doc.get("spec") or {}).get("suspend") is True
    }
    disabled = set()
    parents: dict[str, set[str]] = {}
    for doc in source + live:
        key = _doc_key(doc)
        resource = "/".join(key)
        meta = _meta(doc)
        labels = meta.get("labels") or {}
        annotations = meta.get("annotations") or {}
        if labels.get(reconcile_key) == "disabled" or annotations.get(reconcile_key) == "disabled":
            disabled.add(resource)
        helm_name = labels.get("helm.toolkit.fluxcd.io/name")
        helm_namespace = labels.get("helm.toolkit.fluxcd.io/namespace") or key[1]
        for owner in (
            owners.get(key),
            _owner_from_labels(doc),
            f"HelmRelease/{helm_namespace}/{helm_name}" if helm_name else "",
        ):
            if owner and owner != resource:
                parents.setdefault(resource, set()).add(owner)

    held_back = 0
    for record in records:
        resource = "/".join((record["kind"], record["namespace"], record["name"]))
        pending = [record["owner"], *sorted(parents.get(resource, ()))]
        seen = {resource}
        for owner in pending:
            if owner in seen:
                continue
            if owner in suspended:
                record["suspended"] = owner
                break
            seen.add(owner)
            pending.extend(sorted(parents.get(owner, ())))
        if resource in disabled:
            record["reconcile_disabled"] = True
        held_back += bool(record.get("suspended") or record.get("reconcile_disabled"))
    return {"suspended": sorted(suspended), "reconcile_disabled": sorted(disabled), "held_back": held_back}


def render_warnings(warnings: dict) -> str:
    lines = []
    suspended = warnings.get("suspended") or []
    disabled = warnings.get("reconcile_disabled") or []

    def label(key: str) -> str:
        kind, namespace, name = key.split("/", 2)
        return f"{kind} {_resource_label(kind, namespace, name)}"

    if suspended:
        lines.append("Suspended on the live cluster: " + ", ".join(map(label, suspended)) + ".")
    if disabled:
        excerpt = ", ".join(map(label, disabled[:15]))
        if len(disabled) > 15:
            excerpt += f", +{len(disabled) - 15} more"
        lines.append(f"Reconcile disabled on {len(disabled)} resources: {excerpt}.")
    if suspended or disabled:
        lines.append(f"{warnings.get('held_back', 0)} changes held back by suspended or disabled reconcile.")
    if warnings.get("note"):
        lines.append(warnings["note"])
    if not lines:
        return ""
    lines.append("Only kinds present in the build or inventory are scanned, including Flux Kustomizations and HelmReleases.")
    return cluster_diff.redact_text("\n\n".join(["### ⚠️ Warnings", *lines]))


def _cell(value: str) -> str:
    return str(value).replace("|", "/").replace("\n", " ")


def render_table(records: list[dict]) -> str:
    lines = [
        "| | Kind | Namespace/Name | Owner | WILL ROLL | Changes |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in records:
        hint = item["hint"]
        if item.get("suspended"):
            hint += " · ⏸ not applied until resumed"
        if item.get("reconcile_disabled"):
            hint += " · reconcile disabled: Flux will not apply this change"
        lines.append(
            "| {emoji} | {kind} | {resource} | {owner} | {roll} | {hint} |".format(
                emoji=item["emoji"],
                kind=_cell(item["kind"]),
                resource=_cell(item["resource"]),
                owner=_cell(item["owner"]),
                roll=_cell(item["will_roll"]),
                hint=_cell(hint),
            )
        )
    return "\n".join(lines)


def render_detail(item: dict) -> str:
    diff = item["diff"].rstrip("\n")
    summary = f"{item['emoji']} {item['kind']} {item['resource']}"
    if item.get("suspended"):
        summary += " ⏸"
    return (
        f"<details>\n<summary>{summary}</summary>\n\n"
        f"```diff\n{diff}\n```\n\n"
        "</details>"
    )


def summary_line(records: list[dict]) -> str:
    created = sum(1 for item in records if item["action"] == "created")
    changed = sum(1 for item in records if item["action"] == "changed")
    deleted = sum(1 for item in records if item["action"] == "deleted")
    rolls = sum(1 for item in records if item["will_roll"] == "WILL ROLL")
    return f"**{created} created / {changed} changed / {deleted} deleted, {rolls} workloads will roll**"


def _header(
    *,
    records: list[dict],
    sha: str,
    run_url: str,
    failure: str,
    skipped: dict[str, int],
    warnings: dict,
    api_server: str,
) -> str:
    parts = ["## Live cluster diff", ""]
    if failure.strip():
        parts.extend(["**The diff did not finish.**", "", failure.strip(), ""])
    endpoint = f" at `{api_server}`" if api_server else ""
    parts.extend(
        [
            f"Merge commit `{sha}` compared with the live cluster{endpoint}.",
            "",
            summary_line(records),
            "",
        ]
    )
    warning_section = render_warnings(warnings)
    if warning_section:
        parts.extend([warning_section, ""])
    if records:
        parts.extend([render_table(records), ""])
    else:
        parts.extend(["No resources would change.", ""])
    parts.extend(
        [
            f"Secrets omitted: {skipped.get('secrets', 0)}. "
            f"RBAC objects omitted: {skipped.get('rbac', 0)} "
            "(server-side dry-run of those kinds needs escalate and bind). "
            f"Admission policy objects omitted: {skipped.get('policies', 0)}.",
            "",
        ]
    )
    if run_url:
        parts.extend([f"[Workflow run]({run_url})", ""])
    return "\n".join(parts)



def _split_resource_key(key: str) -> tuple[str, str]:
    kind, rest = key.split("/", 1)
    if "/" in rest:
        namespace, name = rest.split("/", 1)
        label = f"{namespace}/{name}"
    else:
        label = rest
    return kind, label


def _capped_names(names: list[str]) -> str:
    listed = ", ".join(f"`{name}`" for name in names[:POSTED_NAME_CAP])
    extra = len(names) - POSTED_NAME_CAP
    if extra > 0:
        listed += f" and {extra} more"
    return listed


def posted_restart_line(records: list[dict]) -> str:
    names = [item["resource"] for item in records if item.get("will_roll") == "WILL ROLL"]
    if not names:
        return ""
    return f"⚠️ **Will restart ({len(names)}):** {_capped_names(names)}"


def posted_paused_line(warnings: dict) -> str:
    keys: list[str] = []
    seen: set[str] = set()
    for key in (warnings.get("suspended") or []) + (warnings.get("reconcile_disabled") or []):
        if key not in seen:
            seen.add(key)
            keys.append(key)

    def order(key: str) -> tuple[str, str]:
        return _split_resource_key(key)

    keys.sort(key=order)
    if not keys:
        return ""
    fragments = []
    previous = None
    for key in keys[:POSTED_NAME_CAP]:
        kind, label = _split_resource_key(key)
        boxed = f"`{label}`"
        if kind != previous:
            fragments.append(f"{kind} {boxed}")
            previous = kind
        else:
            fragments.append(boxed)
    listed = ", ".join(fragments)
    extra = len(keys) - POSTED_NAME_CAP
    if extra > 0:
        listed += f" and {extra} more"
    return f"⏸️ **Reconciliation paused ({len(keys)}):** {listed}"


def posted_incomplete_line(failure: str, run_url: str = "") -> str:
    if not failure.strip():
        return ""
    names: list[str] = []
    seen: set[str] = set()
    for match in _LIST_FAILURE.finditer(failure):
        name = (match.group(1) or match.group(2) or "").rstrip(".,:;")
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    if names:
        listed = ", ".join(f"`{name}`" for name in names)
        reason = f"couldn't list {listed}, so some changes may be missing."
    else:
        reason = "the live cluster check was incomplete, so some changes may be missing."
    line = f"⚠️ **Incomplete:** {reason}"
    if run_url:
        line += f" [See the logs]({run_url})"
    return line


def posted_table(records: list[dict], run_url: str = "") -> str:
    if not records:
        return "No resources would change."
    lines = ["| Action | Kind | Namespace/Name | Owner |", "| --- | --- | --- | --- |"]
    for item in records[:POSTED_TABLE_CAP]:
        fields = ("emoji", "kind", "resource", "owner")
        lines.append("| " + " | ".join(_cell(item[field]) for field in fields) + " |")
    table = "\n".join(lines)
    extra = len(records) - POSTED_TABLE_CAP
    if extra <= 0:
        return table
    overflow = f"… and {extra} more."
    if run_url:
        overflow += f" The full list is in the [run artifact]({run_url})."
    return f"{table}\n\n{overflow}"


def render_resource_comment(
    records: list[dict],
    *,
    sha: str = "unknown",
    run_url: str = "",
    failure: str = "",
    skipped: dict[str, int] | None = None,
    warnings: dict | None = None,
    projection: capacity.Projection | None = None,
    capacity_unavailable: str = capacity.UNAVAILABLE,
    diff_produced: bool = True,
    api_server: str = "",
) -> tuple[str, str]:
    """Keep the intro/SHA, counts, rollout and hint columns, warnings, skip
    footnote, workflow link, and per-resource details in the artifact only.
    """
    skipped = skipped or {}
    failure = cluster_diff.redact_text(failure)
    safe_records = []
    for item in records:
        copied = dict(item)
        copied["diff"] = cluster_diff.redact_text(item.get("diff") or "")
        copied["hint"] = cluster_diff.redact_text(item.get("hint") or "")
        safe_records.append(copied)
    header = _header(
        records=safe_records,
        sha=sha,
        run_url=run_url,
        failure=failure,
        skipped=skipped,
        warnings=warnings or {},
        api_server=api_server,
    )
    full_details = [render_detail(item) for item in safe_records]
    full = header + "\n".join(full_details) + ("\n" if full_details else "")
    if failure.strip() and not records and projection is None and not diff_produced:
        body = "The live cluster check could not be produced. See the workflow logs for details."
        if run_url:
            body += f"\n\n[Workflow run]({run_url})"
        return body + "\n", full
    parts = [posted_table(safe_records, run_url)]
    incomplete = posted_incomplete_line(failure, run_url)
    if incomplete:
        parts.append(incomplete)
    restart = posted_restart_line(safe_records)
    if restart:
        parts.append(restart)
    paused = posted_paused_line(warnings or {})
    if paused:
        parts.append(paused)
    if projection is not None:
        parts.extend(capacity.render(projection))
    elif capacity_unavailable:
        parts.append(capacity_unavailable)
    if run_url:
        parts.append(f"[Workflow run]({run_url})")
    return "\n\n".join(parts) + "\n", full


def parse_owners(text: str) -> dict[tuple[str, str, str], str]:
    owners = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        kind, namespace, name, owner = line.split("\t", 3)
        owners[(kind, namespace, name)] = owner
    return owners


def load_owners(text: str) -> dict[tuple[str, str, str], str]:
    return parse_owners(text)
