#!/usr/bin/env bash
# Send one real server-side apply and require the admission policy to deny it.
# A successful write means the CI identity can persist changes, so the job fails.
set -euo pipefail

MARKER="${ADMISSION_GUARD_MARKER:-ci-cluster-diff: dry-run only}"
FIELD_MANAGER="${ADMISSION_GUARD_FIELD_MANAGER:-ci-cluster-diff-guard}"
ANNOTATION="${ADMISSION_GUARD_ANNOTATION:-ci.example.com/admission-guard}"
POLICY="${ADMISSION_GUARD_POLICY:-ci-cluster-diff-dry-run-only}"
SUBJECT="${ADMISSION_GUARD_SUBJECT:-the CI identity}"
context=()
if [[ -n "${CLUSTER_DIFF_CONTEXT:-}" ]]; then
  context=(--context "$CLUSTER_DIFF_CONTEXT")
fi
NAMESPACE="${ADMISSION_GUARD_NAMESPACE:-flux-system}"
CONFIGMAP="${ADMISSION_GUARD_CONFIGMAP:-kube-root-ca.crt}"

manifest=$(mktemp)
trap 'rm -f "$manifest"' EXIT
cat > "$manifest" << EOF
apiVersion: v1
kind: ConfigMap
metadata:
  name: ${CONFIGMAP}
  namespace: ${NAMESPACE}
  annotations:
    ${ANNOTATION}: probe
EOF

set +e
output=$(kubectl "${context[@]}" apply --server-side --field-manager="$FIELD_MANAGER" -f "$manifest" 2>&1)
code=$?
set -e

if [[ "$code" -eq 0 ]]; then
  echo "::error::Live server-side apply was accepted. ValidatingAdmissionPolicy $POLICY did not deny $SUBJECT."
  echo "Server-side apply leaves a managedFields entry for $FIELD_MANAGER on ConfigMap $NAMESPACE/$CONFIGMAP even after the annotation is removed. To clear it, edit metadata.managedFields and remove the entry for $FIELD_MANAGER." >&2
  kubectl "${context[@]}" annotate configmap "$CONFIGMAP" -n "$NAMESPACE" "$ANNOTATION-" || true
  printf '%s\n' "$output"
  exit 1
fi

if grep -Fq -- "$MARKER" <<< "$output"; then
  echo "Live server-side apply was denied by the admission policy, as required."
  exit 0
fi

echo "::error::Live write failed, but not with the dry-run-only admission denial."
printf '%s\n' "$output"
exit 1
