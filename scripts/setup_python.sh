#!/usr/bin/env bash
set -euo pipefail

venv=$(mktemp -d "${RUNNER_TEMP}/flux-ci-python.XXXXXX")
python3 -m venv "$venv"
"$venv/bin/python3" -m pip install PyYAML==6.0.2
printf '%s\n' "$venv/bin" >> "$GITHUB_PATH"
