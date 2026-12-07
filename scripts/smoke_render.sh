#!/usr/bin/env bash
# Render this repo without a cluster: flate HelmReleases and recursive flux build.
# Fails if Secret or RBAC objects, or encrypted secret material, remain.
set -euo pipefail

SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/cluster_diff.py"
ROOT=$(cd "${FLUX_ROOT:-.}" && pwd)
FLUX_PATH="${FLUX_PATH:-kubernetes/flux}"
FLUX_FILE="${FLUX_FILE:-kubernetes/flux/flux-system/gotk-sync.yaml}"
FLUX_NAME="${FLUX_NAME:-flux-system}"
FLUX_NAMESPACE="${FLUX_NAMESPACE:-flux-system}"
FLUX_SOURCE="${FLUX_SOURCE:-GitRepository/flux-system/flux-system}"
OUT=$(mktemp -d)
trap 'rm -rf "$OUT"' EXIT

echo "flate build hr"
KUBE_VERSION="${KUBE_VERSION:-1.34.8}"
flate build hr -p "$ROOT" --kube-version "$KUBE_VERSION" --no-progress --log-level error -o yaml \
  | python3 "$SCRIPT" strip-docs --input - --output "$OUT/helm.yaml"
python3 "$SCRIPT" assert-clean "$OUT/helm.yaml"
python3 - "$OUT/helm.yaml" "$SCRIPT" "${REQUIRE_DEPLOYMENTS:-true}" << 'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2]).parent))
import cluster_diff
docs = cluster_diff.load_docs(Path(sys.argv[1]).read_text())
deployments = [doc for doc in docs if doc.get("kind") == "Deployment"]
if not deployments and sys.argv[3] == "true":
    raise SystemExit("flate rendered no Deployments")
missing = [
    doc["metadata"].get("name")
    for doc in deployments
    if not (doc.get("metadata") or {}).get("namespace")
]
if missing:
    raise SystemExit(f"Deployments without a namespace: {missing}")
kinds = {doc.get("kind") for doc in docs}
for banned in ("Secret", "Role", "ClusterRole", "RoleBinding", "ClusterRoleBinding"):
    if banned in kinds:
        raise SystemExit(f"flate output still contains {banned}")
print(f"flate: {len(docs)} objects, {len(deployments)} Deployments")
PY

echo "flux build --recursive --local-sources --dry-run"
flux build kustomization "$FLUX_NAME" \
  --namespace "$FLUX_NAMESPACE" \
  --path "$ROOT/$FLUX_PATH" \
  --kustomization-file "$ROOT/$FLUX_FILE" \
  --recursive \
  --local-sources "$FLUX_SOURCE=$ROOT" \
  --dry-run \
  | python3 "$SCRIPT" strip-docs --input - --output "$OUT/built.yaml"
python3 "$SCRIPT" assert-clean "$OUT/built.yaml"

echo "sanitize + flux build"
python3 "$SCRIPT" sanitize --src "$ROOT" --dst "$OUT/sandbox"
flux build kustomization "$FLUX_NAME" \
  --namespace "$FLUX_NAMESPACE" \
  --path "$OUT/sandbox/$FLUX_PATH" \
  --kustomization-file "$OUT/sandbox/$FLUX_FILE" \
  --recursive \
  --local-sources "$FLUX_SOURCE=$OUT/sandbox" \
  --dry-run \
  | python3 "$SCRIPT" strip-docs --input - --output "$OUT/sanitized-build.yaml"
python3 "$SCRIPT" assert-clean "$OUT/sanitized-build.yaml"
echo "smoke render ok"
