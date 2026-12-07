"""Project Kubernetes requests and estimate placement from a live snapshot."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

Resources = Counter[str]
WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "Pod"}
PROJECTED_KINDS = WORKLOADS | {"PersistentVolumeClaim"}
GIB = 1024**3
FITS = "Workloads the PR changes fit on the cluster as it stands now."
NO_FIT = "Workloads the PR changes do not fit on the cluster as it stands now."
UNAVAILABLE = (
    "Capacity and fit could not be computed because the CI identity could not "
    "list nodes and pods (Forbidden). Grant the CI identity read access to "
    "nodes, pods, persistentvolumes and csistoragecapacities."
)
UNAVAILABLE_CLAIMS = (
    "Capacity and fit could not be computed because the CI identity could not "
    "list persistent volume claims (Forbidden). Grant the CI identity read "
    "access to persistentvolumeclaims."
)
BAR_WIDTH = 10
FILLED, EMPTY = "█", "░"

_SUFFIXES = {
    "n": Decimal("1e-9"), "u": Decimal("1e-6"), "m": Decimal("1e-3"),
    "k": Decimal("1e3"), "K": Decimal("1e3"), "M": Decimal("1e6"),
    "G": Decimal("1e9"), "T": Decimal("1e12"), "P": Decimal("1e15"), "E": Decimal("1e18"),
    "": Decimal(1),
}
_SUFFIXES.update({f"{suffix}i": Decimal(1024) ** power for power, suffix in enumerate("KMGTPE", 1)})
_QUANTITY = re.compile(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)([a-zA-Z]*)")


def mapping(value: object | None) -> dict:
    return value if isinstance(value, dict) else {}


def listing(value: object | None) -> list:
    return value if isinstance(value, list) else []


def quantity(value: str | int | float) -> Decimal:
    match = _QUANTITY.fullmatch(str(value))
    if not match or match.group(2) not in _SUFFIXES:
        raise ValueError(f"bad quantity {value!r}")
    number, suffix = match.groups()
    return Decimal(number) * _SUFFIXES[suffix]


def quantities(values: dict | None) -> Resources:
    return Counter({key: quantity(value) for key, value in mapping(values).items()})


def container_requests(container: dict) -> Resources:
    """Use the limit as the request when a container sets only a limit, as Kubernetes does."""
    resources = mapping(container.get("resources"))
    requests = quantities(resources.get("requests"))
    for resource, amount in quantities(resources.get("limits")).items():
        if resource not in requests:
            requests[resource] = amount
    return requests


def pod_requests(spec: dict) -> Resources:
    """Account for the sidecars running at each stage of pod initialization.

    Kubernetes 1.32+ pod-level spec.resources requests take precedence over
    the container sum for those resources; a pod-level limit still defaults
    as the request when the request is unset. RuntimeClass overhead is added
    on top. LimitRange defaults are not applied.
    """
    steady: Resources = Counter()
    for container in listing(spec.get("containers")):
        steady.update(container_requests(container))
    sidecars: Resources = Counter()
    peak: Resources = Counter()
    for container in listing(spec.get("initContainers")):
        requests = container_requests(container)
        if container.get("restartPolicy") == "Always":
            sidecars.update(requests)
            peak |= sidecars
        else:
            peak |= sidecars + requests
    result = (steady + sidecars) | peak
    for resource, amount in container_requests({"resources": spec.get("resources")}).items():
        result[resource] = amount
    result.update(quantities(spec.get("overhead")))
    return result


def key(doc: dict) -> tuple[str, str, str]:
    meta = mapping(doc.get("metadata"))
    return doc["kind"], meta.get("namespace", ""), meta["name"]


def name(doc: dict) -> str:
    return doc["metadata"]["name"]


def ready(node: dict) -> bool:
    return any(
        item["type"] == "Ready" and item["status"] == "True"
        for item in listing(mapping(node.get("status")).get("conditions"))
    )


def matches(rule: dict, values: dict) -> bool:
    value = values.get(rule["key"])
    options = listing(rule.get("values"))
    operator = rule["operator"]
    if operator == "In":
        return value in options
    if operator == "NotIn":
        return value not in options
    if operator == "Exists":
        return value is not None
    if operator == "DoesNotExist":
        return value is None
    if operator in {"Gt", "Lt"} and value is not None:
        try:
            return int(value) > int(options[0]) if operator == "Gt" else int(value) < int(options[0])
        except ValueError:
            return False
    return False


def tolerates(taint: dict, toleration: dict) -> bool:
    if toleration.get("effect") and toleration["effect"] != taint["effect"]:
        return False
    if toleration.get("operator") == "Exists":
        return not toleration.get("key") or toleration["key"] == taint["key"]
    return toleration.get("key") == taint["key"] and toleration.get("value", "") == taint.get("value", "")


def eligible(spec: dict, node: dict) -> bool:
    node_spec = mapping(node.get("spec"))
    labels = mapping(mapping(node.get("metadata")).get("labels"))
    if node_spec.get("unschedulable") or spec.get("nodeName", name(node)) != name(node):
        return False
    if any(labels.get(label) != value for label, value in mapping(spec.get("nodeSelector")).items()):
        return False
    required = mapping(mapping(spec.get("affinity")).get("nodeAffinity")).get("requiredDuringSchedulingIgnoredDuringExecution")
    if required is not None and not any(
        (term.get("matchExpressions") or term.get("matchFields"))
        and all(matches(rule, labels) for rule in listing(term.get("matchExpressions")))
        and all(matches(rule, {"metadata.name": name(node)}) for rule in listing(term.get("matchFields")))
        for term in listing(mapping(required).get("nodeSelectorTerms"))
    ):
        return False
    return all(
        any(tolerates(taint, item) for item in listing(spec.get("tolerations")))
        for taint in listing(node_spec.get("taints"))
        if taint["effect"] in {"NoSchedule", "NoExecute"}
    )


def active(pod: dict) -> bool:
    status = mapping(pod.get("status"))
    return status.get("phase") in {"Running", "Pending"} and status.get("reason") != "Evicted"


def controller(doc: dict) -> dict:
    return next((ref for ref in listing(mapping(doc.get("metadata")).get("ownerReferences")) if ref.get("controller")), {})


def owner(pod: dict, jobs: dict) -> tuple[str, str, str]:
    _, namespace, pod_name = key(pod)
    ref = controller(pod)
    kind, owner_name = ref.get("kind"), ref.get("name")
    if kind == "ReplicaSet":
        # Deployment ReplicaSets carry the same template hash as their pods.
        template_hash = mapping(mapping(pod.get("metadata")).get("labels")).get("pod-template-hash")
        suffix = f"-{template_hash}"
        if template_hash and owner_name.endswith(suffix):
            return "Deployment", namespace, owner_name.removesuffix(suffix)
    if kind == "Job":
        parent = controller(jobs.get(("Job", namespace, owner_name), {"metadata": {}}))
        if parent.get("kind") == "CronJob":
            return "CronJob", namespace, parent["name"]
    return (kind, namespace, owner_name) if kind else ("Pod", namespace, pod_name)


def workload(doc: dict, current: dict) -> tuple[dict, int]:
    kind, _, _ = key(doc)
    spec = mapping(doc.get("spec"))
    if kind == "Pod":
        return spec, 1
    if kind == "CronJob":
        suspended = bool(spec.get("suspend"))
        spec = spec["jobTemplate"]["spec"]
        if suspended:
            # Suspend stops new Jobs only; the template is still needed
            # to compare requests, and count stays 0 so running pods
            # are not replaced with projected demand.
            return spec["template"]["spec"], 0
    if kind in {"Job", "CronJob"}:
        completed = any(
            condition["type"] in {"Complete", "Failed"} and condition["status"] == "True"
            for condition in listing(mapping(current.get("status")).get("conditions"))
        )
        count = 0 if completed or spec.get("suspend") else spec.get("parallelism", 1)
    else:
        count = spec.get("replicas", 1)
    return spec["template"]["spec"], count


def surge(strategy: dict, count: int, default: int | str) -> int:
    value = mapping(strategy.get("rollingUpdate")).get("maxSurge", default)
    if isinstance(value, str) and value.endswith("%"):
        return (count * int(value[:-1]) + 99) // 100
    return int(value)


@dataclass
class Placement:
    spec: dict
    requests: Resources
    node: str = ""


def fits(requests: Resources, free: Resources) -> bool:
    return all(amount <= free[resource] for resource, amount in requests.items())


def place(placement: Placement, nodes: list[dict], free: dict[str, Resources]) -> bool:
    for node in nodes:
        node_name = name(node)
        if placement.node and placement.node != node_name:
            continue
        if eligible(placement.spec, node) and fits(placement.requests, free[node_name]):
            free[node_name].subtract(placement.requests)
            return True
    return False


def _release(pods: list[dict], free: dict[str, Resources]) -> None:
    for pod in pods:
        spec = pod["spec"]
        if spec.get("nodeName") in free:
            free[spec["nodeName"]].update(pod_requests(spec))


def _placements(
    doc: dict, spec: dict, requests: Resources, count: int, targets: list[dict],
    pods: list[dict], rollout: bool, free: dict[str, Resources],
    steady_free: dict[str, Resources],
) -> tuple[list[Placement], list[Placement]]:
    """Return placements during the rollout and after old replicas go away."""
    kind = doc["kind"]
    config = mapping(doc.get("spec"))
    strategy = config.get("strategy" if kind == "Deployment" else "updateStrategy", {})
    rolling = strategy.get("type", "RollingUpdate") == "RollingUpdate" and rollout and bool(pods) and count > 0
    extra = max(0, count - len(pods))
    fresh = [Placement(spec, requests) for _ in range(extra)]
    if kind == "Deployment" and rollout and strategy.get("type") == "Recreate":
        _release(pods, free)
        _release(pods, steady_free)
        replacements = [Placement(spec, requests) for _ in range(count)]
        return replacements, replacements

    if kind == "Deployment" and rolling and (headroom := surge(strategy, count, "25%")):
        _release(pods, steady_free)
        replacements = [Placement(spec, requests) for _ in range(count)]
        return fresh + [Placement(spec, requests) for _ in range(headroom)], replacements

    target_names = [name(node) for node in targets]
    if kind == "DaemonSet":
        existing = {pod["spec"].get("nodeName"): pod for pod in pods}
        fresh = [Placement(spec, requests, node_name) for node_name in target_names if node_name not in existing]
        if rolling:
            candidates = [node_name for node_name in target_names if node_name in existing]
            candidates.sort(key=lambda node_name: not fits(requests, free[node_name]))
            surges = [Placement(spec, requests, node_name) for node_name in candidates[:surge(strategy, count, 0)]]
            increments = [
                Placement(spec, increment, node_name)
                for node_name in candidates
                if (increment := requests - pod_requests(existing[node_name]["spec"]))
            ]
            return (fresh + surges if surges else fresh + increments), fresh + increments
    elif kind in {"StatefulSet", "Deployment", "CronJob"} and (rolling or kind == "CronJob"):
        for pod in pods[:count]:
            old_spec = pod["spec"]
            node_name = old_spec.get("nodeName")
            increment = requests - pod_requests(old_spec)
            if node_name in target_names:
                if increment:
                    fresh.append(Placement(spec, increment, node_name))
            elif old_spec.get("nodeName") or requests != pod_requests(old_spec):
                fresh.append(Placement(spec, requests))
    return fresh, fresh


def _allocatable(node: dict) -> Resources:
    return quantities(mapping(node.get("status")).get("allocatable"))


def _storage_class(claim: dict, classes: dict[str, dict], volumes: dict[str, dict]) -> str:
    spec = claim["spec"]
    if spec.get("storageClassName") is not None:
        return spec["storageClassName"]
    volume = volumes.get(spec.get("volumeName"), {})
    if volume:
        return volume["spec"].get("storageClassName", "")
    defaults = [
        item for item in classes.values()
        if mapping(mapping(item.get("metadata")).get("annotations")).get("storageclass.kubernetes.io/is-default-class") == "true"
    ]
    return name(max(defaults, key=lambda item: item["metadata"].get("creationTimestamp", ""))) if defaults else ""


def _claim_totals(claims: dict, classes: dict, volumes: dict) -> Resources:
    totals: Resources = Counter()
    for claim in claims.values():
        storage_class = _storage_class(claim, classes, volumes)
        totals[storage_class] += quantity(mapping(mapping(mapping(claim.get("spec")).get("resources")).get("requests")).get("storage", 0))
    return totals


def _storage(
    snapshot: dict[str, list[dict]], before: dict, after: dict, disk: Decimal,
) -> tuple[Decimal, Decimal, Decimal, str, bool] | None:
    classes = {name(doc): doc for doc in snapshot.get("storageclasses", [])}
    volumes = {name(doc): doc for doc in snapshot.get("persistentvolumes", [])}
    current = _claim_totals(before, classes, volumes)
    desired = _claim_totals(after, classes, volumes)
    csi: Resources = Counter()
    for item in snapshot.get("csistoragecapacities", []):
        if item.get("capacity") is not None:
            storage_class = item["storageClassName"]
            # A driver may report the same pool for multiple topologies.
            csi[storage_class] = max(csi[storage_class], quantity(item["capacity"]))
    local = {
        storage_class for storage_class, doc in classes.items()
        if doc.get("provisioner") == "rancher.io/local-path"
    } | {"local-path"}
    known_classes = set(classes) | set(desired) | set(current)
    csi_classes = set(csi) & (known_classes | local)
    disk_classes = (local - csi_classes) & known_classes if disk else set()
    if not csi_classes and not disk_classes:
        return None
    disk_used = sum(desired[item] for item in disk_classes)
    disk_current = sum(current[item] for item in disk_classes)
    groups = [(csi[item], current[item], desired[item]) for item in sorted(csi_classes)]
    if disk_classes:
        groups.append((disk, disk_current, disk_used))
    storage_fits = all(new <= total or new <= old for total, old, new in groups)
    used = sum(new for _, _, new in groups)
    previous = sum(old for _, old, _ in groups)
    pool = sum(total for total, _, _ in groups)
    signals = []
    if disk_classes:
        signals.append(f"{', '.join(sorted(disk_classes))} volume requests against node disk")
    if csi_classes:
        signals.append(f"{', '.join(sorted(csi_classes))} volume requests against reported CSIStorageCapacity")
    caption = "Disk counts " + " and ".join(signals) + "."
    unknown = (set(classes) | set(desired)) - csi_classes - disk_classes
    extras = []
    for storage_class in sorted(unknown):
        reason = "the NAS capacity is unknown" if storage_class == "nfs-csi" else "pool capacity is unknown"
        extras.append(f"{storage_class or 'unclassified'} volumes are left out because {reason}")
    if extras:
        caption = caption.rstrip(".") + "; " + "; ".join(extras) + "."
    return used, previous, pool, caption, storage_fits


def _put_template_claims(claims: dict, doc: dict, count: int) -> None:
    _, namespace, workload_name = key(doc)
    spec = doc["spec"]
    start = mapping(spec.get("ordinals")).get("start", 0)
    for template in listing(spec.get("volumeClaimTemplates")):
        for ordinal in range(start, start + count):
            claim_name = f"{name(template)}-{workload_name}-{ordinal}"
            claim = {
                "kind": "PersistentVolumeClaim",
                "metadata": {"namespace": namespace, "name": claim_name},
                "spec": template["spec"],
            }
            claims.setdefault(key(claim), claim)


def _unplaced(
    placements: list[Placement], nodes: list[dict], free: dict[str, Resources],
) -> list[Placement]:
    # Try the most constrained placements first to avoid spending their only node.
    placements.sort(key=lambda item: (
        sum(eligible(item.spec, node) and (not item.node or item.node == name(node)) for node in nodes),
        -item.requests["memory"], -item.requests["cpu"],
    ))
    return [item for item in placements if not place(item, nodes, free)]


@dataclass
class Projection:
    used: Resources
    before: Resources
    pool: Resources
    storage_used: Decimal
    storage_before: Decimal
    storage_pool: Decimal
    caption: str
    verdict: str


def project(snapshot: dict[str, list[dict]], changes: list[dict]) -> Projection:
    """Apply changed controller and PVC states to the observed pod and claim requests."""
    nodes = [node for node in snapshot["nodes"] if ready(node)]
    pool: Resources = Counter()
    free = {name(node): _allocatable(node) for node in nodes}
    for allocatable in free.values():
        pool.update(allocatable)
    used: Resources = Counter()
    ready_names = set(free)
    pods_by_owner = defaultdict(list)
    jobs = {key(job): job for job in snapshot.get("jobs", [])}
    unbound = []
    for pod in snapshot["pods"]:
        if not active(pod):
            continue
        spec = pod["spec"]
        node_name = spec.get("nodeName")
        if node_name and node_name not in ready_names:
            continue
        requests = pod_requests(spec)
        used.update(requests)
        pods_by_owner[owner(pod, jobs)].append(pod)
        if node_name in free:
            free[node_name].subtract(requests)
        elif not node_name:
            unbound.append(pod)

    baseline = used.copy()
    current_claims = {key(doc): doc for doc in snapshot.get("persistentvolumeclaims", [])}
    desired_claims = current_claims.copy()
    placements = []
    steady = []
    steady_free = {node_name: resources.copy() for node_name, resources in free.items()}
    released_pending = set()
    steady_released_pending = set()
    for change in changes:
        current = change.get("current") or {}
        desired = change.get("desired") or {}
        kind, _, _ = object_key = key(desired or current)
        if kind == "PersistentVolumeClaim":
            if desired:
                desired_claims[object_key] = desired
            else:
                desired_claims.pop(object_key, None)
            continue
        if kind not in WORKLOADS:
            continue
        pods = pods_by_owner[object_key]
        for pod in pods:
            used.subtract(pod_requests(pod["spec"]))
        if not desired:
            # Deleted workloads count against current placement until they go away.
            continue
        spec, count = workload(desired, current)
        targets = [node for node in nodes if eligible(spec, node)]
        if kind == "DaemonSet":
            count = len(targets)
        requests = pod_requests(spec)
        request_delta = True
        if kind == "CronJob" and current:
            current_spec, _ = workload(current, current)
            request_delta = bool(current_spec) and requests != pod_requests(current_spec)
        # Keep running CronJob pods in used: suspend only stops new Jobs,
        # and a schedule-only edit must not count not-yet-running jobs.
        keep_running = kind == "CronJob" and current and (not request_delta or count == 0)
        if keep_running:
            for pod in pods:
                used.update(pod_requests(pod["spec"]))
        else:
            used.update({resource: amount * count for resource, amount in requests.items()})
        if kind == "StatefulSet":
            _put_template_claims(desired_claims, desired, count)
        rollout = change.get("rollout", False)
        if keep_running:
            continue
        during, after = _placements(desired, spec, requests, count, targets, pods, rollout, free, steady_free)
        placements.extend(during)
        steady.extend(after)
        if kind == "Deployment" and rollout:
            strategy = mapping(mapping(desired.get("spec")).get("strategy"))
            if strategy.get("type") == "Recreate":
                released_pending.update(key(pod) for pod in pods)
                steady_released_pending.update(key(pod) for pod in pods)
            elif count > 0 and surge(strategy, count, "25%"):
                steady_released_pending.update(key(pod) for pod in pods)

    for pod in unbound:
        placement = Placement(pod["spec"], pod_requests(pod["spec"]))
        if key(pod) not in released_pending:
            place(placement, nodes, free)
        if key(pod) not in steady_released_pending:
            place(placement, nodes, steady_free)
    pending = [_unplaced(placements, nodes, free), _unplaced(steady, nodes, steady_free)]
    disk = pool["ephemeral-storage"]
    storage = _storage(snapshot, current_claims, desired_claims, disk)
    if storage is None:
        storage = (
            used["ephemeral-storage"], baseline["ephemeral-storage"], disk,
            "Disk counts pod ephemeral-storage requests against node disk; "
            "no persistent PVC pool size was available.",
            True,
        )
    storage_used, storage_before, storage_pool, caption, storage_fits = storage
    verdict = FITS if not any(pending) and storage_fits else NO_FIT
    return Projection(
        used, baseline, pool, storage_used, storage_before, storage_pool, caption, verdict,
    )


def _quantize(value: Decimal, places: int) -> str:
    quantized = Decimal(value).quantize(Decimal(10) ** -places, rounding=ROUND_HALF_UP)
    return f"{quantized:.{places}f}"


def _cells(after: Decimal, pool: Decimal) -> str:
    """Fill from the rounded percent so the bar matches the number on the line."""
    after, pool = Decimal(after), Decimal(pool)
    if pool <= 0 or after <= 0:
        return EMPTY * BAR_WIDTH
    if after >= pool:
        return FILLED * BAR_WIDTH
    percent = int((after * 100 / pool).to_integral_value(rounding=ROUND_HALF_UP))
    filled = int((Decimal(percent) * BAR_WIDTH / 100).to_integral_value(rounding=ROUND_HALF_UP))
    filled = max(filled, 1)
    return FILLED * min(filled, BAR_WIDTH) + EMPTY * (BAR_WIDTH - min(filled, BAR_WIDTH))


def _int_or_tenths(value: Decimal) -> str:
    quantized = Decimal(value).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    if quantized == quantized.to_integral_value():
        return str(int(quantized))
    return f"{quantized:.1f}"


def _amount(value: Decimal, kind: str) -> tuple[str, str]:
    value = Decimal(value)
    if kind == "cpu":
        return _int_or_tenths(value), "cores"
    gib = value / GIB
    if kind == "storage":
        # Integer GiB, rounded via tenths so 59.5 displays as 60.
        tenths = gib.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        return str(int(tenths.to_integral_value(rounding=ROUND_HALF_UP))), "GiB"
    return _quantize(gib, 1), "GiB"


def _delta_abs(change: Decimal, kind: str) -> str:
    sign = "+" if change > 0 else "-"
    amount = abs(Decimal(change))
    if kind == "cpu":
        if amount < 1:
            millicores = int((amount * 1000).to_integral_value(rounding=ROUND_HALF_UP))
            return f"{sign}{millicores}m"
        return f"{sign}{_int_or_tenths(amount)} cores"
    mebibytes = amount / (1024 ** 2)
    if mebibytes < 1024:
        if mebibytes == mebibytes.to_integral_value():
            return f"{sign}{int(mebibytes)} MiB"
        return f"{sign}{_quantize(mebibytes, 1)} MiB"
    gib = amount / GIB
    if gib == gib.to_integral_value():
        return f"{sign}{int(gib)} GiB"
    return f"{sign}{_quantize(gib, 1)} GiB"


def _delta_percent(change: Decimal, pool: Decimal) -> str:
    change, pool = Decimal(change), Decimal(pool)
    if pool <= 0:
        return "+0%"
    percent = (change * 100 / pool).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    sign = "+" if percent >= 0 else ""
    if percent == percent.to_integral_value():
        return f"{sign}{int(percent)}%"
    return f"{sign}{percent:.1f}%"


def _percent(after: Decimal, pool: Decimal) -> str:
    after, pool = Decimal(after), Decimal(pool)
    if pool <= 0:
        return "0%"
    return f"{int((after * 100 / pool).to_integral_value(rounding=ROUND_HALF_UP))}%"


def _rows(projection: Projection) -> list[tuple[str, str, Decimal, Decimal, Decimal]]:
    return [
        ("CPU", "cpu", Decimal(projection.before["cpu"]), Decimal(projection.used["cpu"]), Decimal(projection.pool["cpu"])),
        ("Mem", "memory", Decimal(projection.before["memory"]), Decimal(projection.used["memory"]), Decimal(projection.pool["memory"])),
        ("Disk", "storage", Decimal(projection.storage_before), Decimal(projection.storage_used), Decimal(projection.storage_pool)),
    ]


def bars(projection: Projection) -> str:
    """Compact two-line used-vs-capacity bars for a fenced GitHub comment."""
    lines = []
    for label, kind, before, after, pool in _rows(projection):
        used_text, unit = _amount(after, kind)
        pool_text, _ = _amount(pool, kind)
        lines.append(f"{label:<4} [{_cells(after, pool)}]{_percent(after, pool):>5}")
        detail = f"     {used_text} / {pool_text} {unit}"
        change = after - before
        if change != 0:
            detail += f" ({_delta_abs(change, kind)}, {_delta_percent(change, pool)})"
        lines.append(detail)
    return "```\n" + "\n".join(lines) + "\n```"


def summary(projection: Projection) -> str:
    """Plain-text line naming only the requests this PR changes, with numbers in bold."""
    parts = []
    for word, kind, before, after, pool in (
        ("CPU", "cpu", Decimal(projection.before["cpu"]), Decimal(projection.used["cpu"]), Decimal(projection.pool["cpu"])),
        ("memory", "memory", Decimal(projection.before["memory"]), Decimal(projection.used["memory"]), Decimal(projection.pool["memory"])),
        ("disk", "storage", Decimal(projection.storage_before), Decimal(projection.storage_used), Decimal(projection.storage_pool)),
    ):
        change = after - before
        if change == 0:
            continue
        parts.append((word, _delta_abs(change, kind), _delta_percent(change, pool)))
    if not parts:
        return "This PR doesn't change resource requests."
    clauses = []
    for index, (word, amount, percent) in enumerate(parts):
        clause = f"{word} by **{amount}** (**{percent}**"
        if index == len(parts) - 1:
            clause += " of cluster capacity)"
        else:
            clause += ")"
        clauses.append(clause)
    return "This PR changes " + ", ".join(clauses) + "."


def render(projection: Projection) -> list[str]:
    return [bars(projection) + "\n" + summary(projection), projection.caption, projection.verdict]
