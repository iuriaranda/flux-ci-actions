#!/usr/bin/env bash
set -euo pipefail

SCRIPT="$(dirname "${BASH_SOURCE[0]}")/flate_comment.py"
OUT_DIR="${OUT_DIR:-${RUNNER_TEMP}/flate}"
mkdir -p "$OUT_DIR"
OUT_DIR=$(cd "$OUT_DIR" && pwd)
export OUT_DIR NO_COLOR=1
: > "$OUT_DIR/flate.diff"
: > "$OUT_DIR/flate-diff.err"
: > "$OUT_DIR/flate-test.log"
rm -f "$OUT_DIR/flate.json"

common=(--path "$FLATE_PATH" --kube-version "$KUBE_VERSION" --no-progress)
[[ -z "$ALLOW_MISSING_KINDS" ]] || common+=(--allow-missing-kinds "$ALLOW_MISSING_KINDS")
[[ -z "$SKIP_KINDS" ]] || common+=(--skip-kinds "$SKIP_KINDS")
strip=()
while IFS= read -r attr; do
  [[ -z "$attr" ]] || strip+=(--strip-attr "$attr")
done <<< "$STRIP_ATTRS"

test_status=0
# Clear FLATE_BASE from the setup action so test renders the whole tree.
flate test --base= "${common[@]}" > "$OUT_DIR/flate-test.log" 2>&1 || test_status=$?
cat "$OUT_DIR/flate-test.log"

diff_status=0
if [[ "$test_status" -eq 0 ]]; then
  flate diff --base "$PR_BASE_SHA" "${common[@]}" "${strip[@]}" -o json \
    > "$OUT_DIR/flate.json" 2> "$OUT_DIR/flate-diff.err" || diff_status=$?
  cat "$OUT_DIR/flate-diff.err"
fi

FLATE_VERSION="$(flate --version | awk '{print $NF}')"
TEST_STATUS="$test_status" DIFF_STATUS="$diff_status" FLATE_VERSION="$FLATE_VERSION" \
  python3 "$SCRIPT"

if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
  {
    printf 'comment-path=%s/comment.md\n' "$OUT_DIR"
    printf 'full-comment-path=%s/comment-full.md\n' "$OUT_DIR"
    printf 'test-status=%s\ndiff-status=%s\n' "$test_status" "$diff_status"
  } >> "$GITHUB_OUTPUT"
fi

if [[ "$test_status" -ne 0 ]]; then
  exit "$test_status"
fi
exit "$diff_status"
