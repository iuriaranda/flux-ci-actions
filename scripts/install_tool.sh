#!/usr/bin/env bash
# Install a versioned Linux release into a runner-local directory.
set -euo pipefail

tool=$1
version=${2#v}
if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+([.-][a-zA-Z0-9.]+)?$ ]]; then
  echo "A concrete $tool version is required." >&2
  exit 1
fi

case "$(uname -m)" in
  x86_64) arch=amd64 ;;
  aarch64) arch=arm64 ;;
  *) echo "Unsupported runner architecture" >&2; exit 1 ;;
esac

temp=$(mktemp -d "${RUNNER_TEMP}/flux-ci-tool.XXXXXX")
trap 'rm -rf "$temp"' EXIT
dest=$(mktemp -d "${RUNNER_TEMP}/flux-ci-bin.XXXXXX")

case "$tool" in
  kubeconform)
    url="https://github.com/yannh/kubeconform/releases/download/v$version"
    asset="kubeconform-linux-$arch.tar.gz"
    if [[ "$version" == 0.8.0 ]]; then
      case "$arch" in
        amd64) sha256=9bc2bffbf71f261128533edaf912153948b7ff238f9a531ae6d34466ec287883 ;;
        arm64) sha256=1f53fc8e81258197a35e8603054162a5af1de8c5af13746c71ab680d9534ed87 ;;
      esac
      printf '%s  %s\n' "$sha256" "$asset" > "$temp/check"
    else
      curl -fsSL --retry 3 "$url/CHECKSUMS" -o "$temp/checksums"
      awk -v asset="$asset" '$2 == asset || $2 == "*" asset {print}' "$temp/checksums" > "$temp/check"
    fi
    ;;
  flate)
    url="https://github.com/home-operations/flate/releases/download/v$version"
    asset="flate_${version}_linux_${arch}.tar.gz"
    curl -fsSL --retry 3 "$url/$asset.sha256" -o "$temp/checksums"
    awk -v asset="$asset" 'NF {print $1 "  " asset}' "$temp/checksums" > "$temp/check"
    ;;
  yq)
    url="https://github.com/mikefarah/yq/releases/download/v$version"
    asset="yq_linux_$arch"
    ;;
  *) echo "Unknown tool: $tool" >&2; exit 1 ;;
esac

curl -fsSL --retry 3 "$url/$asset" -o "$temp/$asset"
if [[ "$tool" == yq ]]; then
  install -m 0755 "$temp/$asset" "$dest/yq"
else
  (cd "$temp" && sha256sum --check --strict check)
  tar -xzf "$temp/$asset" -C "$dest" "$tool"
fi
printf '%s\n' "$dest" >> "$GITHUB_PATH"
