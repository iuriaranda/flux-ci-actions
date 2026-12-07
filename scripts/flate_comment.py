#!/usr/bin/env python3
"""Build the sticky pull-request comment from `flate diff -o json`."""

import json
import os
import sys
from pathlib import Path

# GitHub rejects comment bodies over 65536 characters. Stay under that, and
# never spend the budget on the summary table.
MAX_COMMENT = 60000
# Cap one resource before looking at the total, so one chart cannot crowd
# out the others. Further shrinking happens only if the comment is still long.
MAX_DETAIL = 8000

ADDED = "added"
CHANGED = "changed"
REMOVED = "removed"
EMOJI = {ADDED: "🟢", CHANGED: "🟡", REMOVED: "🔴"}
STATUS_ORDER = {CHANGED: 0, ADDED: 1, REMOVED: 2}

# Helm and checksum metadata. A trailing slash on a pattern is a prefix.
# `checksum/` does not match `checksum.config.*`, so that prefix is separate.
NOISE_ATTRS = (
    "helm.sh/chart",
    "checksum/",
    "checksum.",
    "checksum",
    "app.kubernetes.io/version",
    "app.kubernetes.io/managed-by",
    "heritage",
    "chart",
    "kubectl.kubernetes.io/default-container",
)


def main() -> int:
    out = Path(os.environ["OUT_DIR"])
    comment = render_comment(out)
    (out / "comment-full.md").write_text(comment["full"])
    (out / "comment.md").write_text(comment["posted"])
    print(
        f"wrote comment ({len(comment['posted'])} bytes, "
        f"full {len(comment['full'])} bytes)"
    )
    return 0


def render_comment(out: Path) -> dict:
    base = os.environ.get("PR_BASE_SHA", "")
    head = os.environ.get("PR_HEAD_SHA", "")
    kube = os.environ.get("KUBE_VERSION", "")
    version = os.environ.get("FLATE_VERSION", "")
    run_url = os.environ.get("RUN_URL", "")
    test_status = int(os.environ.get("TEST_STATUS", "0"))
    diff_status = int(os.environ.get("DIFF_STATUS", "0"))
    test_log = _read(out / "flate-test.log")
    err_text = _read(out / "flate-diff.err")

    header = (
        f"{os.environ.get('COMMENT_TITLE', '## Flate rendered diff')}\n\n"
        f"Base `{base}` · head `{head}` · Kubernetes `{kube}` · flate `{version}`\n\n"
        "Secrets are excluded. Missing Secret inputs are tolerated, so SOPS "
        "decryption is not required. Checksum annotations and Helm chart "
        "metadata are omitted.\n\n"
    )

    if test_status != 0 or diff_status != 0:
        which = "flate test" if test_status != 0 else "flate diff"
        code = test_status if test_status != 0 else diff_status
        log = (test_log if test_status != 0 else (err_text or _read(out / "flate.json"))).strip()
        log = log or "(no output)"
        shown, truncated = _clip(log, 20000)
        body = (
            f"**Render failed.** `{which}` exited {code}.\n\n"
            + _fence(shown, "text")
        )
        if truncated:
            body += (
                "\n_Log truncated. The full output is the "
                f"[`flate-diff` artifact]({run_url})._\n"
            )
        text = header + body
        return {"full": text, "posted": text}

    changes = _load_changes(out / "flate.json")
    rows = [row for row in (_prepare(change) for change in changes) if row is not None]
    if not rows:
        text = (
            header
            + "**0 added / 0 changed / 0 removed**\n\n"
            + "No rendered changes. Kustomizations and HelmReleases render the "
            + "same as the base branch.\n"
        )
        return {"full": text, "posted": text}

    counts = {ADDED: 0, CHANGED: 0, REMOVED: 0}
    for row in rows:
        counts[row["status"]] += 1
    summary = (
        f"**{counts[ADDED]} added / {counts[CHANGED]} changed / "
        f"{counts[REMOVED]} removed**\n\n"
    )
    table = _table(rows)
    groups = _groups(rows)
    full_details = _details(groups, limit=None)
    full = header + summary + table + "\n" + full_details
    posted, truncated = _fit(header + summary + table, groups, run_url)
    if truncated:
        posted += (
            "\n_Some resource diffs are truncated. The full comment is the "
            f"[`flate-diff` artifact]({run_url})._\n"
        )
    return {"full": full, "posted": posted}


def _load_changes(path: Path) -> list:
    raw = _read(path).strip()
    if not raw:
        return []
    data = json.loads(raw)
    documents = data if isinstance(data, list) else [data]
    changes = []
    for document in documents:
        changes.extend(document.get("changes") or [])
    return changes


def _prepare(change: dict):
    old = _strip(change.get("old"))
    new = _strip(change.get("new"))
    status = change.get("status") or CHANGED
    if status == CHANGED and old == new:
        return None
    edits = [] if status != CHANGED else _edits(old, new)
    if status == CHANGED and not edits:
        return None
    parent = change.get("parent") or {}
    return {
        "status": status,
        "kind": change.get("kind") or "",
        "namespace": change.get("namespace") or "",
        "name": change.get("name") or "",
        "owner_kind": parent.get("kind") or "Kustomization",
        "owner_namespace": parent.get("namespace") or "",
        "owner_name": parent.get("name") or "",
        "edits": edits,
        "old": old,
        "new": new,
    }


def _strip(value):
    if isinstance(value, list):
        return [_strip(item) for item in value]
    if not isinstance(value, dict):
        return value
    cleaned = {}
    for key, item in value.items():
        if key in ("resourceVersion", "uid", "generation", "creationTimestamp", "managedFields"):
            continue
        if key in ("annotations", "labels") and isinstance(item, dict):
            kept = {name: _strip(body) for name, body in item.items() if not _noisy(name)}
            if kept:
                cleaned[key] = kept
            continue
        cleaned[key] = _strip(item)
    return cleaned


def _noisy(key: str) -> bool:
    for pattern in NOISE_ATTRS:
        if pattern.endswith("/") or pattern.endswith("."):
            if key.startswith(pattern):
                return True
        elif key == pattern:
            return True
    return False


def _edits(old, new, path=""):
    if old == new:
        return []
    if isinstance(old, dict) and isinstance(new, dict):
        edits = []
        for key in list(dict.fromkeys([*old, *new])):
            child = f"{path}.{key}" if path else key
            if key not in old:
                edits.append({"path": child, "old": None, "new": new[key], "kind": "added"})
            elif key not in new:
                edits.append({"path": child, "old": old[key], "new": None, "kind": "removed"})
            else:
                edits.extend(_edits(old[key], new[key], child))
        return edits
    if isinstance(old, list) and isinstance(new, list) and _named(old) and _named(new):
        return _named_list_edits(old, new, path)
    return [{"path": path or "(root)", "old": old, "new": new, "kind": "changed"}]


def _named(items: list) -> bool:
    return bool(items) and all(isinstance(item, dict) and item.get("name") for item in items)


def _named_list_edits(old: list, new: list, path: str):
    old_by = {item["name"]: item for item in old}
    new_by = {item["name"]: item for item in new}
    edits = []
    for name in list(dict.fromkeys([*old_by, *new_by])):
        child = f"{path}[name={name}]"
        if name not in old_by:
            edits.append({"path": child, "old": None, "new": new_by[name], "kind": "added"})
        elif name not in new_by:
            edits.append({"path": child, "old": old_by[name], "new": None, "kind": "removed"})
        else:
            edits.extend(_edits(old_by[name], new_by[name], child))
    return edits


def _table(rows: list) -> str:
    lines = [
        "| | Kind | Namespace/Name | Owner | What changed |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in _sorted(rows):
        lines.append(
            "| {emoji} {status} | {kind} | `{resource}` | {owner} | {hint} |".format(
                emoji=EMOJI[row["status"]],
                status=row["status"],
                kind=_cell(row["kind"]),
                resource=_cell(row["namespace"] + "/" + row["name"]),
                owner=_cell(_owner(row)),
                hint=_cell(_hint(row)),
            )
        )
    return "\n".join(lines) + "\n"


def _groups(rows: list) -> list:
    grouped = {}
    for row in _sorted(rows):
        grouped.setdefault(_owner(row), []).append(row)
    return list(grouped.items())


def _details(groups: list, limit) -> str:
    parts = []
    for owner, rows in groups:
        parts.append(f"\n### {owner}\n")
        for row in rows:
            body = _resource_diff(row)
            note = ""
            if limit == 0:
                body = "_Diff omitted so the summary stays intact. See the artifact._\n"
            elif limit is not None and len(body) > limit:
                body, _ = _clip(body, max(limit, 200))
                note = "\n\n_Diff truncated. The full resource diff is in the artifact._\n"
            summary = (
                f"{EMOJI[row['status']]} {row['status']} "
                f"{row['kind']} {row['namespace']}/{row['name']}"
            )
            parts.append(
                "<details>\n"
                f"<summary>{summary}</summary>\n\n"
                f"{body}{note}\n"
                "</details>\n"
            )
    return "".join(parts)


def _fit(prefix: str, groups: list, run_url: str):
    full_details = _details(groups, limit=None)
    if len(prefix) + len(full_details) <= MAX_COMMENT - 400:
        capped = _details(groups, limit=MAX_DETAIL)
        if len(prefix) + len(capped) <= MAX_COMMENT - 400:
            return prefix + "\n" + capped, capped != full_details
    # Shrink the largest resource bodies until the comment fits. The summary
    # table in `prefix` is not modified.
    budget = MAX_COMMENT - 400
    limit = MAX_DETAIL
    posted = prefix + "\n" + _details(groups, limit=limit)
    while len(posted) > budget and limit > 0:
        limit = 0 if limit <= 280 else limit // 2
        posted = prefix + "\n" + _details(groups, limit=limit)
    if len(posted) > budget:
        posted = (
            prefix.rstrip()
            + "\n\n_Resource diffs omitted so the summary stays intact. "
            + "See the artifact._\n"
        )
    return posted, True


def _resource_diff(row: dict) -> str:
    if row["status"] == ADDED:
        return _fence(_yaml(row["new"]), "yaml")
    if row["status"] == REMOVED:
        return _fence(_yaml(row["old"]), "yaml")
    lines = []
    for edit in row["edits"]:
        label = _short_path(edit["path"])
        if edit["kind"] == "added":
            lines.append(f"{label}: added\n{_value_block(edit['new'])}")
        elif edit["kind"] == "removed":
            lines.append(f"{label}: removed\n{_value_block(edit['old'])}")
        else:
            lines.append(
                f"{label}:\n{_value_block(edit['old'], prefix='- ')}"
                f"{_value_block(edit['new'], prefix='+ ')}"
            )
    return "\n".join(lines) if lines else "_No field changes after stripping Helm metadata._\n"


def _value_block(value, prefix: str = "") -> str:
    rendered = _yaml(value).splitlines() or ["null"]
    if len(rendered) == 1 and len(rendered[0]) < 160 and prefix:
        return f"{prefix}{rendered[0]}\n"
    if len(rendered) == 1 and not prefix:
        return f"`{rendered[0]}`\n"
    return _fence("\n".join(prefix + line if prefix else line for line in rendered), "diff" if prefix else "yaml")


def _hint(row: dict) -> str:
    if row["status"] == ADDED:
        return "added"
    if row["status"] == REMOVED:
        return "removed"
    labels = []
    for edit in row["edits"]:
        label = _hint_label(edit)
        if label not in labels:
            labels.append(label)
    if not labels:
        return "changed"
    labels.sort(key=_hint_rank)
    shown = labels[:4]
    extra = len(labels) - len(shown)
    text = ", ".join(shown)
    if extra:
        text += f", +{extra} more"
    return text


def _hint_label(edit: dict) -> str:
    path = edit["path"]
    if "chart.spec.version" in path:
        return "chart version"
    if path.endswith(".image"):
        return _short_path(path)
    if path in ("spec.replicas", "spec.values.replicaCount") or path.endswith(".replicaCount"):
        return "spec.replicas" if path == "spec.replicas" else "replicaCount"
    if path.startswith("metadata.labels"):
        return "labels"
    if path.startswith("metadata.annotations"):
        return "annotations"
    if ".env" in path:
        return "env"
    if ".resources" in path:
        return "resources"
    if edit["kind"] in (ADDED, REMOVED) and path.endswith("]") and "[name=" in path:
        name = path.split("[name=")[-1][:-1]
        parent = path.rsplit("[name=", 1)[0].rsplit(".", 1)[-1]
        if parent == "containers":
            return f"{edit['kind']} {name} container"
        return f"{edit['kind']} {name}"
    return _short_path(path)


def _hint_rank(label: str) -> tuple:
    if label == "chart version":
        return (0, label)
    if label.endswith(" image"):
        return (1, label)
    if "replica" in label:
        return (2, label)
    if label.startswith("added ") or label.startswith("removed "):
        return (3, label)
    if label == "env":
        return (4, label)
    if label == "resources":
        return (5, label)
    if label in ("labels", "annotations"):
        return (9, label)
    return (6, label)


def _short_path(path: str) -> str:
    if path.endswith("chart.spec.version") or path == "spec.chart.spec.version":
        return "chart version"
    if path.endswith(".image") or path.endswith("].image"):
        container = ""
        marker = "[name="
        if marker in path:
            container = path.split(marker)[-1].split("]")[0]
        return f"{container} image".strip()
    if path.endswith(".replicaCount") or path == "spec.replicas":
        return path.split(".")[-1] if path != "spec.replicas" else "spec.replicas"
    trimmed = path
    for prefix in (
        "spec.template.spec.",
        "spec.values.",
        "spec.",
    ):
        if trimmed.startswith(prefix):
            trimmed = trimmed[len(prefix):]
            break
    return trimmed


def _owner(row: dict) -> str:
    name = row["owner_namespace"] + "/" + row["owner_name"] if row["owner_namespace"] else row["owner_name"]
    return f"{row['owner_kind']} {name}".strip()


def _sorted(rows: list) -> list:
    return sorted(
        rows,
        key=lambda row: (
            0 if row["owner_kind"] == "Kustomization" else 1,
            _owner(row),
            STATUS_ORDER.get(row["status"], 9),
            row["kind"],
            row["namespace"],
            row["name"],
        ),
    )


def _yaml(value, indent: int = 0) -> str:
    pad = "  " * indent
    if isinstance(value, dict):
        if not value:
            return "{}"
        lines = []
        for key, item in value.items():
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{pad}{key}:")
                lines.append(_yaml(item, indent + 1))
            else:
                lines.append(f"{pad}{key}: {_scalar(item)}")
        return "\n".join(lines)
    if isinstance(value, list):
        if not value:
            return "[]"
        lines = []
        for item in value:
            if isinstance(item, (dict, list)) and item:
                rendered = _yaml(item, indent + 1).splitlines()
                lines.append(f"{pad}- {rendered[0].lstrip()}")
                lines.extend(rendered[1:])
            else:
                lines.append(f"{pad}- {_scalar(item)}")
        return "\n".join(lines)
    return _scalar(value)


def _scalar(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    text = str(value)
    if text == "" or any(ch in text for ch in ":#{}[]&*!|>%@`'\"\n") or text.strip() != text:
        return json.dumps(text)
    return text


def _fence(text: str, lang: str) -> str:
    ticks = "```"
    while ticks in text:
        ticks += "`"
    return f"{ticks}{lang}\n{text.rstrip()}\n{ticks}\n"


def _clip(text: str, limit: int):
    if len(text) <= limit:
        return text, False
    cut = text[:limit]
    newline = cut.rfind("\n")
    if newline > 0:
        cut = cut[:newline]
    return cut.rstrip() + "\n", True


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _read(path: Path) -> str:
    if not path.exists():
        return ""
    return path.read_text(errors="replace")


if __name__ == "__main__":
    sys.exit(main())
