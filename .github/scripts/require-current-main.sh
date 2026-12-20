#!/usr/bin/env bash
# Refuse publication or durable state changes from superseded Pages attempts.
set -euo pipefail

if [[ "${GITHUB_REF:-}" != refs/heads/main || ! "${GITHUB_SHA:-}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "::error::Pages mutations require a valid main-branch workflow revision." >&2
  exit 1
fi

if ! latest="$(gh api --hostname github.com "repos/${GITHUB_REPOSITORY:?}/git/ref/heads/main" --jq '.object.sha')"; then
  echo "::error::Could not verify the current main revision; Pages mutation was refused." >&2
  exit 1
fi
if [[ "$latest" != "$GITHUB_SHA" ]]; then
  echo "::error::This Pages attempt no longer matches main. Start a new workflow on current main; do not rerun this attempt." >&2
  exit 1
fi

echo "PASS: Pages attempt matches current main"
