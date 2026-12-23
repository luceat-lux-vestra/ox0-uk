#!/usr/bin/env bash
# Resolve the latest Stackage LTS snapshot in the verified GHC series that
# includes LiquidHaskell, write curation/cabal.project.freeze, and emit
# `snapshot` and `ghc_version` outputs for GitHub Actions (or stdout locally).
#
# Usage:
#   bash .github/scripts/resolve-stackage-lts.sh [--output <freeze-file>]
set -euo pipefail

FALLBACK_SNAPSHOT="lts-24.73"
FALLBACK_GHC_VERSION="9.10.3"
# Admit a new GHC series only after the full baseline, negative control and
# native/static checks pass on that series. LTS 25.0 / 9.12.5 validated
# the reflected predicates and both Cabal byte-array providers.
VERIFIED_GHC_SERIES="9.12"
LTS_URL="https://www.stackage.org/lts/cabal.config"
FALLBACK_URL="https://www.stackage.org/${FALLBACK_SNAPSHOT}/cabal.config"

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd -P)"
FREEZE_FILE="$REPO_ROOT/curation/cabal.project.freeze"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --output)
      [[ $# -ge 2 ]] || { echo "ERROR: --output requires a path" >&2; exit 1; }
      FREEZE_FILE="$2"
      shift 2
      ;;
    *)
      echo "ERROR: Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

TMP_CFG="$(mktemp)"
TMP_FREEZE=""
trap 'rm -f "$TMP_CFG"; if [[ -n "$TMP_FREEZE" ]]; then rm -f "$TMP_FREEZE"; fi' EXIT

fetch_snapshot() {
  local url="$1"
  curl -fsSL \
    --retry 3 \
    --retry-delay 2 \
    --connect-timeout 15 \
    --max-time 30 \
    -A "ox0-uk-ci/2.1 (+https://ox0.uk/)" \
    "$url" -o "$TMP_CFG"
}

read_compatible_snapshot() {
  local expected_series="$1"
  SNAPSHOT="$(sed -nE 's|^-- Stackage snapshot from: https?://www\.stackage\.org/snapshot/([a-zA-Z0-9._-]+).*|\1|p' "$TMP_CFG" | head -n 1)"
  GHC_VERSION="$(sed -nE 's|^with-compiler:[[:space:]]*ghc-([0-9]+\.[0-9]+\.[0-9]+).*|\1|p' "$TMP_CFG" | head -n 1)"
  GHC_MAJOR="${GHC_VERSION%.*}"

  if [[ -z "$SNAPSHOT" || -z "$GHC_VERSION" ]]; then
    echo "Could not parse the snapshot or GHC version."
    return 1
  elif [[ "$GHC_MAJOR" != "$expected_series" ]]; then
    echo "$SNAPSHOT uses GHC $GHC_VERSION outside verified series $expected_series."
    return 1
  elif ! grep -Eq '(^|[[:space:],])liquidhaskell[[:space:]]*==' "$TMP_CFG"; then
    echo "$SNAPSHOT does not include LiquidHaskell."
    return 1
  fi
}

USED_FALLBACK=0
if ! fetch_snapshot "$LTS_URL"; then
  FALLBACK_REASON="Failed to fetch $LTS_URL."
elif ! read_compatible_snapshot "$VERIFIED_GHC_SERIES" >&2; then
  FALLBACK_REASON="Latest Stackage LTS has no verified proof toolchain."
else
  FALLBACK_REASON=""
fi

if [[ -n "$FALLBACK_REASON" ]]; then
  echo "::warning::$FALLBACK_REASON Falling back to verified $FALLBACK_SNAPSHOT." >&2
  fetch_snapshot "$FALLBACK_URL"
  if ! read_compatible_snapshot "${FALLBACK_GHC_VERSION%.*}" >&2 ||
     [[ "$SNAPSHOT" != "$FALLBACK_SNAPSHOT" || "$GHC_VERSION" != "$FALLBACK_GHC_VERSION" ]]; then
    printf 'ERROR: Could not resolve the expected verified fallback %s/GHC %s; received %s/GHC %s.\n' \
      "$FALLBACK_SNAPSHOT" "$FALLBACK_GHC_VERSION" "${SNAPSHOT:-unparsed}" "${GHC_VERSION:-unparsed}" >&2
    exit 1
  fi
  USED_FALLBACK=1
fi

mkdir -p "$(dirname -- "$FREEZE_FILE")"
# Strip `with-compiler:` from cabal.project.freeze (haskell-actions/setup installs the
# resolved GHC version directly, and Cabal 3 freeze files carry constraints only).
TMP_FREEZE="$(mktemp "$FREEZE_FILE.tmp.XXXXXX")"
grep -Ev '^with-compiler:' "$TMP_CFG" > "$TMP_FREEZE"
mv -f -- "$TMP_FREEZE" "$FREEZE_FILE"
TMP_FREEZE=""

echo "Resolved Stackage LTS: snapshot=${SNAPSHOT} ghc=${GHC_VERSION} ghc_major=${GHC_MAJOR} fallback=${USED_FALLBACK}"
echo "Wrote Cabal freeze constraints to ${FREEZE_FILE}"

if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
  printf 'snapshot=%s\n' "$SNAPSHOT" >> "$GITHUB_OUTPUT"
  printf 'ghc_version=%s\n' "$GHC_VERSION" >> "$GITHUB_OUTPUT"
  printf 'ghc_major=%s\n' "$GHC_MAJOR" >> "$GITHUB_OUTPUT"
  printf 'used_fallback=%s\n' "$USED_FALLBACK" >> "$GITHUB_OUTPUT"
fi
