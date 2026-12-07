#!/usr/bin/env bash
# Compare the pull request merge commit with the live cluster.
# Writes cluster-diff-comment.md. Exits non-zero when the diff cannot be produced
# or when cluster capacity cannot be computed. A no-fit verdict does not fail the
# job unless CLUSTER_DIFF_FAIL_ON_NO_FIT is set.
set -euo pipefail

SCRIPT="$(dirname "${BASH_SOURCE[0]}")/cluster_diff.py"
ROOT=$(cd "${FLUX_ROOT:-.}" && pwd)
FLUX_PATH="${FLUX_PATH:-kubernetes/flux}"
FLUX_FILE="${FLUX_FILE:-kubernetes/flux/flux-system/gotk-sync.yaml}"
FLUX_NAME="${FLUX_NAME:-flux-system}"
FLUX_NAMESPACE="${FLUX_NAMESPACE:-flux-system}"
FLUX_SOURCE="${FLUX_SOURCE:-GitRepository/flux-system/flux-system}"
context=()
if [[ -n "${CLUSTER_DIFF_CONTEXT:-}" ]]; then
  context=(--context "$CLUSTER_DIFF_CONTEXT")
fi
OUT="${CLUSTER_DIFF_OUT:-cluster-diff-out}"
COMMENT="${CLUSTER_DIFF_COMMENT:-cluster-diff-comment.md}"
SHA="${CLUSTER_DIFF_SHA:-${GITHUB_SHA:-unknown}}"
RUN_URL="${CLUSTER_DIFF_RUN_URL:-}"
API_SERVER=$(kubectl "${context[@]}" config view --minify -o jsonpath='{.clusters[0].cluster.server}' 2>/dev/null || true)
API_SERVER="${API_SERVER:-the configured endpoint}"
export CLUSTER_DIFF_API="$API_SERVER"
CONTEXT_LABEL=""
if [[ -n "${CLUSTER_DIFF_CONTEXT:-}" ]]; then
  CONTEXT_LABEL="--context $CLUSTER_DIFF_CONTEXT "
fi
KUBE_VERSION="${CLUSTER_DIFF_KUBE_VERSION:-${KUBE_VERSION:-1.34.8}}"

mkdir -p "$OUT" "$(dirname "$COMMENT")"
OUT=$(cd "$OUT" && pwd)
export CLUSTER_DIFF_OUT="$OUT"
: > "$OUT/failure.txt"
: > "$OUT/flux.diff"
: > "$OUT/helm.diff"
: > "$OUT/helm.yaml"
: > "$OUT/owners.tsv"
: > "$OUT/dryrun-unchanged.txt"
: > "$OUT/warning-note.txt"
rm -f "$OUT/changes.json" "$OUT/warnings.json" "$OUT/capacity-changes.json"
rm -rf "$OUT/capacity"
mkdir -p "$OUT/capacity"
echo '{"secrets":0,"rbac":0,"policies":0}' > "$OUT/skipped.json"

export NO_COLOR=1
# Set CLUSTER_DIFF_DEBUG_KEYS=Kind/namespace/name,... to dump source, merged and live copies.
export TERM="${TERM:-dumb}"

note_failure() {
  printf '%s\n' "$1" >> "$OUT/failure.txt"
  echo "::error::$1" >&2
}

write_comment() {
  local code=0
  python3 "$SCRIPT" comment \
    --changes "$OUT/changes.json" \
    --warnings "$OUT/warnings.json" \
    --capacity-dir "$OUT/capacity" \
    --capacity-changes "$OUT/capacity-changes.json" \
    --skipped "$OUT/skipped.json" \
    --failure "$OUT/failure.txt" \
    --sha "$SHA" \
    --run-url "$RUN_URL" \
    --output "$COMMENT" \
    --full "$OUT/comment-full.md" || code=$?
  if [[ ! -s "$COMMENT" ]]; then
    printf '%s\n' "The live cluster check could not be produced. See the workflow logs for details." > "$COMMENT"
    [[ "$code" -eq 0 ]] && code=1
  fi
  return "$code"
}

cleanup() {
  rm -rf \
    "$OUT/sandbox" \
    "$OUT/live.yaml" \
    "$OUT/one-live.yaml" \
    "$OUT/one-hr.yaml" \
    "$OUT/batches" \
    "$OUT/merged-kustomize.yaml" \
    "$OUT/merged-helm.yaml" \
    "$OUT/desired.yaml"
}

finish() {
  local result=$?
  if [[ "$result" -ne 0 && ! -f "$OUT/changes.json" && ! -s "$OUT/failure.txt" ]]; then
    note_failure "The live cluster diff stopped before producing resource records."
  fi
  write_comment || result=$?
  cleanup
  exit "$result"
}
trap finish EXIT

run_flux_diff() {
  local name=$1 namespace=$2 path=$3 file=$4
  shift 4
  local err="$OUT/flux-${namespace}-${name}.err"
  local out="$OUT/flux-${namespace}-${name}.out"
  local code=0
  flux "${context[@]}" diff kustomization "$name" \
    --namespace "$namespace" \
    --path "$path" \
    --kustomization-file "$file" \
    --recursive \
    --local-sources "$FLUX_SOURCE=$OUT/sandbox" \
    --progress-bar=false \
    --timeout 5m \
    "$@" \
    > "$out" 2> "$err" || code=$?
  {
    echo "## flux diff kustomization ${namespace}/${name} (exit ${code})"
    cat "$out"
  } >> "$OUT/flux.diff"
  if [[ "$code" -eq 0 || "$code" -eq 1 ]]; then
    return 0
  fi
  if [[ "$code" -eq 2 ]] && python3 "$SCRIPT" classify-flux-error --file "$err"; then
    {
      echo
      echo "Ignored inventory GET failures for Secret and RBAC objects."
      echo "Those kinds are not in the CI ClusterRole, so prune cannot read them."
      cat "$err"
    } >> "$OUT/flux.diff"
    return 0
  fi
  note_failure "flux diff kustomization ${namespace}/${name} failed with exit ${code}."
  {
    echo
    echo "stderr:"
    cat "$err"
  } >> "$OUT/flux.diff"
  return 1
}

dry_run_merge() {
  # Server-side dry-run so the comment diffs the object the apiserver would store.
  local input=$1 manager=$2 dest=$3
  local report="$OUT/dryrun-${manager}-failures.txt"
  local errors="$OUT/dryrun-${manager}.err"
  : > "$errors"
  if ! python3 "$SCRIPT" dry-run-merge \
    --input "$input" --manager "$manager" --dest "$dest" \
    --unchanged "$OUT/dryrun-unchanged.txt" --errors "$errors" > "$report"; then
    note_failure "Could not collect server-side dry-run results for ${manager}."
  fi
  local failure
  while IFS= read -r failure; do
    note_failure "$failure"
  done < "$report"
  cat "$errors" >> "$OUT/failure.txt"
}

helm_diff() {
  local batch_dir="$OUT/batches/helm-diff"
  python3 "$SCRIPT" split-batches --input "$OUT/helm.yaml" --dest "$batch_dir" --size 20 >/dev/null
  local batch code err
  err="$OUT/kubectl-diff.err"
  shopt -s nullglob
  for batch in "$batch_dir"/batch-*.yaml; do
    code=0
    kubectl "${context[@]}" diff --server-side --force-conflicts --field-manager=helm-controller -f "$batch" \
      > "$OUT/kubectl-diff.out" 2> "$err" || code=$?
    cat "$OUT/kubectl-diff.out" >> "$OUT/helm.diff"
    if [[ "$code" -eq 0 || "$code" -eq 1 ]]; then
      continue
    fi
    note_failure "kubectl ${CONTEXT_LABEL}diff --field-manager=helm-controller failed for ${batch} (exit ${code})."
    cat "$err" >> "$OUT/helm.diff"
  done
  shopt -u nullglob
}

fetch_capacity() {
  local output=$1
  shift
  local attempt=1
  while true; do
    if kubectl "${context[@]}" get "$@" -o json --request-timeout=30s \
      > "$OUT/capacity/$output.json" 2> "$OUT/capacity/$output.err"; then
      rm -f "$OUT/capacity/$output.err"
      return 0
    fi
    if [[ "$attempt" -eq 1 ]] && grep -qiE 'timed? out|timeout|deadline exceeded' "$OUT/capacity/$output.err"; then
      echo "Retrying capacity input $output after a timeout." >&2
      attempt=2
      continue
    fi
    rm -f "$OUT/capacity/$output.json"
    echo "Could not read capacity input $output. See capacity/$output.err." >&2
    {
      echo "Could not read capacity input $output:"
      cat "$OUT/capacity/$output.err"
    } >> "$OUT/failure.txt"
    return 0
  done
}

if kubectl "${context[@]}" get namespace kube-system -o name > "$OUT/ns.txt" 2> "$OUT/ns.err"; then
  echo "API server accepted the CI identity"
else
  if grep -qi 'forbidden' "$OUT/ns.err"; then
    rbac_hint=""
    if [[ -n "${CLUSTER_DIFF_RBAC_HINT:-}" ]]; then
      rbac_hint=" ${CLUSTER_DIFF_RBAC_HINT}"
    fi
    note_failure "Reached ${API_SERVER}, but getting namespaces was forbidden. Grant the CI identity permission to read namespaces and perform server-side dry-run.${rbac_hint}"
  else
    note_failure "Could not reach the Kubernetes API at ${API_SERVER}."
  fi
  cat "$OUT/ns.err" >> "$OUT/failure.txt"
  exit 1
fi

python3 "$SCRIPT" sanitize --src "$ROOT" --dst "$OUT/sandbox" --counts "$OUT/skipped.json"

echo "flux diff kustomization $FLUX_NAME --recursive --local-sources"
run_flux_diff \
  "$FLUX_NAME" \
  "$FLUX_NAMESPACE" \
  "$OUT/sandbox/$FLUX_PATH" \
  "$OUT/sandbox/$FLUX_FILE" || true

# A Kustomization that is not on the cluster yet is reported as created and is
# not expanded by --recursive. Diff that tree from the merge commit as well.
python3 "$SCRIPT" created-kustomizations --file "$OUT/flux.diff" > "$OUT/created.tsv" || true
python3 "$SCRIPT" list-kustomizations --src "$ROOT" > "$OUT/kustomizations.tsv"
while IFS=$'\t' read -r namespace name; do
  [[ -n "${name:-}" ]] || continue
  if [[ "$namespace" == "$FLUX_NAMESPACE" && "$name" == "$FLUX_NAME" ]]; then
    continue
  fi
  rel=""
  file=""
  while IFS=$'\t' read -r ks_ns ks_name ks_path ks_file; do
    if [[ "$ks_ns" == "$namespace" && "$ks_name" == "$name" ]]; then
      rel=${ks_path#./}
      file=$ks_file
      break
    fi
  done < "$OUT/kustomizations.tsv"
  if [[ -z "$file" ]]; then
    note_failure "Kustomization ${namespace}/${name} was created in the diff, but its manifest was not found."
    continue
  fi
  echo "flux diff new kustomization ${namespace}/${name}"
  run_flux_diff "$name" "$namespace" "$OUT/sandbox/$rel" "$OUT/sandbox/$file" --ignore-not-found || true
done < "$OUT/created.tsv"

echo "flux build for inventory comparison"
if flux "${context[@]}" build kustomization "$FLUX_NAME" \
  --namespace "$FLUX_NAMESPACE" \
  --path "$ROOT/$FLUX_PATH" \
  --kustomization-file "$ROOT/$FLUX_FILE" \
  --recursive \
  --local-sources "$FLUX_SOURCE=$ROOT" \
  --dry-run \
  | python3 "$SCRIPT" strip-docs --input - --output "$OUT/built.yaml"; then
  if ! python3 "$SCRIPT" assert-clean "$OUT/built.yaml"; then
    note_failure "flux build output still contained Secrets or RBAC after stripping."
  fi
else
  note_failure "flux build kustomization --recursive --dry-run failed."
fi

echo "flate build hr"
while IFS=$'\t' read -r namespace name; do
  [[ -n "${name:-}" ]] || continue
  echo "flate build hr ${namespace}/${name}"
  if flate build hr "$name" -n "$namespace" -p "$ROOT" \
    --kube-version "$KUBE_VERSION" --no-progress --log-level error -o yaml \
    | python3 "$SCRIPT" strip-docs --input - --output "$OUT/one-hr.yaml"; then
    if ! python3 "$SCRIPT" assert-clean "$OUT/one-hr.yaml"; then
      note_failure "HelmRelease ${namespace}/${name} still contained Secrets or RBAC after stripping."
      continue
    fi
    python3 "$SCRIPT" append-owned \
      --input "$OUT/one-hr.yaml" \
      --owner "HelmRelease/${namespace}/${name}" \
      --yaml-out "$OUT/helm.yaml" \
      --owners-out "$OUT/owners.tsv" >/dev/null
  else
    note_failure "flate build hr ${namespace}/${name} failed."
  fi
done < <(python3 "$SCRIPT" list-helmreleases --src "$ROOT")
if [[ -s "$OUT/helm.yaml" ]]; then
  helm_diff
  : > "$OUT/merged-helm.yaml"
  dry_run_merge "$OUT/helm.yaml" helm-controller "$OUT/merged-helm.yaml"
fi

if [[ -f "$OUT/built.yaml" ]]; then
  : > "$OUT/merged-kustomize.yaml"
  dry_run_merge "$OUT/built.yaml" kustomize-controller "$OUT/merged-kustomize.yaml"
fi

echo "Collecting live objects and Kustomization inventory"
if ! kubectl "${context[@]}" get kustomizations.kustomize.toolkit.fluxcd.io -A -o json > "$OUT/inventory.json" 2> "$OUT/inventory.err"; then
  note_failure "Could not read Kustomization inventory, so deletions may be missing."
  cat "$OUT/inventory.err" >> "$OUT/failure.txt"
  rm -f "$OUT/inventory.json"
fi
if ! kubectl "${context[@]}" get helmreleases.helm.toolkit.fluxcd.io -A -o json \
  --request-timeout=30s > "$OUT/live-helmreleases.json" 2> "$OUT/live-helmreleases.err"; then
  rm -f "$OUT/live-helmreleases.json"
  echo "Could not list live HelmReleases. HelmRelease comparisons and warnings may be incomplete." \
    | tee "$OUT/warning-note.txt" >&2
fi

: > "$OUT/source.yaml"
[[ -f "$OUT/built.yaml" ]] && cat "$OUT/built.yaml" >> "$OUT/source.yaml"
[[ -s "$OUT/helm.yaml" ]] && cat "$OUT/helm.yaml" >> "$OUT/source.yaml"
: > "$OUT/merged.yaml"
[[ -f "$OUT/merged-kustomize.yaml" ]] && cat "$OUT/merged-kustomize.yaml" >> "$OUT/merged.yaml"
[[ -f "$OUT/merged-helm.yaml" ]] && cat "$OUT/merged-helm.yaml" >> "$OUT/merged.yaml"

if ! kubectl "${context[@]}" api-resources --namespaced=false --no-headers --request-timeout=30s 2>/dev/null \
  | awk '$(NF-1) == "false" {
      version = $(NF-2)
      group = sub(/\/.*/, "", version) ? version : ""
      print group "\t" $NF
    }' | sort -u > "$OUT/cluster-scoped-kinds.txt"; then
  : > "$OUT/cluster-scoped-kinds.txt"
fi

rm -rf "$OUT/live.d"
mkdir -p "$OUT/live.d"
if [[ -s "$OUT/source.yaml" || -f "$OUT/built.yaml" ]]; then
  fetch_args=(--input "$OUT/source.yaml" --cluster-scoped "$OUT/cluster-scoped-kinds.txt")
  if [[ -f "$OUT/inventory.json" && -f "$OUT/built.yaml" ]]; then
    fetch_args+=(--inventory "$OUT/inventory.json" --built "$OUT/built.yaml")
  fi
  python3 "$SCRIPT" list-fetch "${fetch_args[@]}" > "$OUT/fetch.tsv"
  fetch_i=0
  while IFS=$'\t' read -r resource namespaced; do
    [[ -n "${resource:-}" ]] || continue
    case "$resource" in
      Kustomization.kustomize.toolkit.fluxcd.io)
        [[ -f "$OUT/inventory.json" ]] && continue
        ;;
      HelmRelease.helm.toolkit.fluxcd.io)
        continue
        ;;
    esac
    fetch_i=$((fetch_i + 1))
    fetched=0
    if [[ "$namespaced" == "yes" ]]; then
      if kubectl "${context[@]}" get "$resource" -A -o json > "$OUT/live.d/${fetch_i}.json" 2> "$OUT/live.err"; then
        fetched=1
      fi
    fi
    if [[ "$fetched" -eq 0 ]]; then
      if kubectl "${context[@]}" get "$resource" -o json > "$OUT/live.d/${fetch_i}.json" 2> "$OUT/live.err"; then
        fetched=1
      fi
    fi
    if [[ "$fetched" -eq 0 ]]; then
      rm -f "$OUT/live.d/${fetch_i}.json"
      note_failure "Could not list ${resource}."
      cat "$OUT/live.err" >> "$OUT/failure.txt"
    fi
  done < "$OUT/fetch.tsv"
fi

echo "Collecting cluster capacity inputs"
fetch_capacity nodes nodes
fetch_capacity pods pods -A
fetch_capacity persistentvolumeclaims persistentvolumeclaims -A
fetch_capacity persistentvolumes persistentvolumes
fetch_capacity storageclasses storageclasses
fetch_capacity csistoragecapacities csistoragecapacities.storage.k8s.io -A
fetch_capacity jobs jobs.batch -A

diff_args=(
  --source "$OUT/source.yaml"
  --live "$OUT/live.d"
  --owners "$OUT/owners.tsv"
  --cluster-scoped "$OUT/cluster-scoped-kinds.txt"
  --unchanged "$OUT/dryrun-unchanged.txt"
  --inventory "$OUT/inventory.json"
  --helmreleases "$OUT/live-helmreleases.json"
  --warnings "$OUT/warnings.json"
  --warning-note "$OUT/warning-note.txt"
  --capacity-changes "$OUT/capacity-changes.json"
  --output "$OUT/changes.json"
)
[[ -s "$OUT/merged.yaml" ]] && diff_args+=(--merged "$OUT/merged.yaml")
[[ -f "$OUT/built.yaml" ]] && diff_args+=(--built "$OUT/built.yaml")
python3 "$SCRIPT" diff-resources "${diff_args[@]}" || note_failure "Could not build the per-resource diff."

if [[ -s "$OUT/failure.txt" ]]; then
  exit 1
fi
