#!/usr/bin/env bash
set -euo pipefail

comment="$CLUSTER_DIFF_COMMENT"
output="$CLUSTER_DIFF_OUT"
mkdir -p "$(dirname "$comment")"
comment="$(cd "$(dirname "$comment")" && pwd)/$(basename "$comment")"
fallback="The live cluster check could not be produced. See the workflow logs for details."
printf '%s\n' "$fallback" > "$comment"

mkdir -p "$output"
output=$(cd "$output" && pwd)
printf '%s\n' "$fallback" > "$output/comment-full.md"
{
  printf 'comment-path=%s\n' "$comment"
  printf 'full-comment-path=%s/comment-full.md\n' "$output"
  printf 'output-dir=%s\n' "$output"
} >> "$GITHUB_OUTPUT"
