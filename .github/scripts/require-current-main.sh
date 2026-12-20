#!/usr/bin/env bash
# Refuse publication or durable state changes from superseded Pages attempts.
set -euo pipefail

if [[ "${GITHUB_REF:-}" != refs/heads/main || ! "${GITHUB_SHA:-}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "::error::Pages mutations require a valid main-branch workflow revision." >&2
  exit 1
fi

if [[ ! "${GITHUB_RUN_ATTEMPT:-}" =~ ^[1-9][0-9]*$ ||
      "${EXPECTED_REV:-}" != "$GITHUB_SHA:$GITHUB_RUN_ATTEMPT" ]]; then
  echo "::error::Pages binary does not belong to this workflow attempt. Dispatch a fresh run on current main; do not rerun only failed jobs." >&2
  exit 1
fi

if [[ "${1:-}" == --verify-artifacts ]]; then
  if [[ "${PAGES_ARTIFACT:-}" != "ox0-pages-$GITHUB_RUN_ATTEMPT" ||
        "${STAGED_ARTIFACT:-}" != "ox0-staged-$GITHUB_RUN_ATTEMPT" ||
        "${PROPOSED_ARTIFACT:-}" != "ox0-proposed-state-$GITHUB_RUN_ATTEMPT" ]]; then
    echo "::error::Pages stage does not belong to this workflow attempt. Dispatch a fresh run on current main; do not rerun only failed jobs." >&2
    exit 1
  fi
elif [[ $# -ne 0 ]]; then
  echo "::error::Unexpected Pages revision guard arguments." >&2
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
