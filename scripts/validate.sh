#!/usr/bin/env bash
set -euo pipefail

if [[ "${RUN_KUBECONFORM:-true}" == true ]]; then
  schemas=()
  while IFS= read -r location; do
    [[ -z "$location" ]] || schemas+=(-schema-location "$location")
  done <<< "$SCHEMA_LOCATIONS"
  # Additional arguments are whitespace-separated without shell expansion.
  read -r -a extra <<< "${KUBECONFORM_ARGS//$'\n'/ }"
  kubeconform "${schemas[@]}" -kubernetes-version "$KUBE_VERSION" "${extra[@]}" "$VALIDATE_PATH"
fi

if [[ "${RUN_FLUX_BUILD:-true}" == true ]]; then
  if [[ ! -e "$VALIDATE_PATH" ]]; then
    printf 'Manifest path does not exist: %s\n' "$VALIDATE_PATH" >&2
    exit 1
  fi
  while IFS= read -r -d '' file; do
    grep -Fq 'kustomize.toolkit.fluxcd.io/v1' "$file" || continue
    selector='[select(.kind == "Kustomization" and .apiVersion == "kustomize.toolkit.fluxcd.io/v1")] | .[]'
    names=$(yq eval-all "$selector | .metadata.name" "$file")
    paths=$(yq eval-all "$selector | .spec.path" "$file")
    mapfile -t names <<< "$names"
    mapfile -t paths <<< "$paths"
    for i in "${!names[@]}"; do
      [[ -n "${names[$i]}" ]] || continue
      echo "==> Building ${names[$i]} (path: ${paths[$i]}, source: $file)"
      flux build kustomization "${names[$i]}" \
        --path "${paths[$i]}" --kustomization-file "$file" --dry-run > /dev/null
    done
  done < <(find "$VALIDATE_PATH" -type f \( -name '*.yaml' -o -name '*.yml' \) -print0)
fi
