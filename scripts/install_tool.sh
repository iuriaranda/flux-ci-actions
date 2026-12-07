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
    ;;
  flate)
    url="https://github.com/home-operations/flate/releases/download/v$version"
    asset="flate_${version}_linux_${arch}.tar.gz"
    ;;
  yq)
    url="https://github.com/mikefarah/yq/releases/download/v$version"
    asset="yq_linux_$arch"
    ;;
  *) echo "Unknown tool: $tool" >&2; exit 1 ;;
esac

script_dir=$(dirname -- "${BASH_SOURCE[0]}")
sha256=$(awk -v tool="$tool" -v version="$version" -v arch="$arch" '
  $1 == tool && $2 == version && $3 == arch {
    if (++matches > 1 || NF != 4) exit 1
    print $4
  }
' "$script_dir/checksums.txt")

if [[ -z "$sha256" ]]; then
  case "$tool" in
    kubeconform)
      curl -fsSL --retry 3 "$url/CHECKSUMS" -o "$temp/checksums"
      sha256=$(awk -v asset="$asset" '$2 == asset || $2 == "*" asset {print $1}' "$temp/checksums")
      ;;
    flate)
      curl -fsSL --retry 3 "$url/$asset.sha256" -o "$temp/checksums"
      sha256=$(awk 'NF {print $1}' "$temp/checksums")
      ;;
    yq)
      curl -fsSL --retry 3 "$url/checksums_hashes_order" -o "$temp/hashes_order"
      curl -fsSL --retry 3 "$url/checksums" -o "$temp/checksums"
      column=$(awk '$1 == "SHA-256" {print NR + 1}' "$temp/hashes_order")
      if [[ "$column" =~ ^[0-9]+$ ]]; then
        sha256=$(awk -v asset="$asset" -v column="$column" '$1 == asset {print $column}' "$temp/checksums")
      fi
      ;;
  esac
fi

if [[ ! "$sha256" =~ ^[[:xdigit:]]{64}$ ]]; then
  echo "No valid SHA-256 checksum for $tool $version ($arch)." >&2
  exit 1
fi

printf '%s  %s\n' "$sha256" "$asset" > "$temp/check"
curl -fsSL --retry 3 "$url/$asset" -o "$temp/$asset"
(cd "$temp" && sha256sum --check --strict check)
if [[ "$tool" == yq ]]; then
  install -m 0755 "$temp/$asset" "$dest/yq"
else
  tar -xzf "$temp/$asset" -C "$dest" "$tool"
fi
printf '%s\n' "$dest" >> "$GITHUB_PATH"
