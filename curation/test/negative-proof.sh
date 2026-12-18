#!/usr/bin/env bash
# Negative proof verification harness:
#   1. Unless --skip-baseline is passed (e.g. in CI immediately after lib:proof-core
#      passed verification), confirms an UNMODIFIED build of lib:proof-core passes
#      LiquidHaskell inside the isolated temp workspace.
#   2. Mutates Retention.hs to violate the fail-closed visibility invariant and
#      verifies that LiquidHaskell specifically rejects the broken proof
#      (UNSAFE / Liquid Type Mismatch), rather than passing on an unrelated
#      compiler or configuration failure.
#
# Usage:
#   bash curation/test/negative-proof.sh [--skip-baseline]
set -euo pipefail

SKIP_BASELINE=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-baseline)
      SKIP_BASELINE=1
      shift
      ;;
    *)
      echo "ERROR: Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CURATION_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

cp -r "$CURATION_DIR/ox0-curation.cabal" \
      "$CURATION_DIR/cabal.project" \
      "$CURATION_DIR/src-proof" \
      "$CURATION_DIR/src" \
      "$CURATION_DIR/app" \
      "$CURATION_DIR/test" \
      "$TMP_DIR/"

for opt in cabal.project.freeze cabal.project.local; do
  if [[ -f "$CURATION_DIR/$opt" ]]; then
    cp "$CURATION_DIR/$opt" "$TMP_DIR/$opt"
  fi
done

if [[ "$SKIP_BASELINE" -eq 0 ]]; then
  echo "Step 1/2: Verifying unmodified baseline proof-core succeeds in temp workspace..."
  if ! (cd "$TMP_DIR" && cabal build lib:proof-core --flags="+verify-proofs" -j >"$TMP_DIR/baseline.log" 2>&1); then
    echo "FAIL: Unmodified baseline proof-core failed to build in negative-proof harness!" >&2
    cat "$TMP_DIR/baseline.log" >&2
    exit 1
  fi
else
  echo "Step 1/2: Skipped baseline proof-core build (--skip-baseline; already verified in prior CI step)."
fi

echo "Step 2/2: Injecting Retention fail-closed violation and checking for LiquidHaskell rejection..."
MUTATED="$TMP_DIR/src-proof/Ox0/Proof/Retention.hs"
cp "$MUTATED" "$TMP_DIR/Retention.orig.hs"
sed 's/| riVisibilityFailure r[[:space:]]*= False/| riVisibilityFailure r              = True/' "$MUTATED" > "$MUTATED.tmp"
mv "$MUTATED.tmp" "$MUTATED"

if cmp -s "$TMP_DIR/Retention.orig.hs" "$MUTATED"; then
  echo "FAIL: Negative-proof mutation did not modify Retention.hs!" >&2
  exit 1
fi

set +e
(cd "$TMP_DIR" && cabal build lib:proof-core --flags="+verify-proofs" -j >"$TMP_DIR/mutated.log" 2>&1)
STATUS=$?
set -e

if [[ "$STATUS" -eq 0 ]]; then
  echo "FAIL: LiquidHaskell accepted a broken Retention proof!" >&2
  cat "$TMP_DIR/mutated.log" >&2
  exit 1
fi

if ! grep -Eq 'Retention\.hs' "$TMP_DIR/mutated.log" \
   || ! grep -Eiq 'UNSAFE|Liquid Type Mismatch' "$TMP_DIR/mutated.log"; then
  echo "FAIL: Build failed for an unrelated reason (no LiquidHaskell proof-rejection diagnostic for Retention.hs found)!" >&2
  cat "$TMP_DIR/mutated.log" >&2
  exit 1
fi

echo "PASS: LiquidHaskell explicitly rejected the broken Retention invariant."
