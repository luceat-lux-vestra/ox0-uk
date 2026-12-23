#!/usr/bin/env bash
# Prove pristine sources first, then reject one intentionally broken
# retention invariant using a separate, empty build directory. Cabal's global
# store is still shared, but no previous in-project proof objects can be reused.
set -euo pipefail
if [[ $# -ne 0 ]]; then
  echo "Usage: bash curation/test/negative-proof.sh" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CURATION_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

cp -R "$CURATION_DIR/LICENSE" "$CURATION_DIR/ox0-curation.cabal" \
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

echo "Step 1/2: Verify the unmodified proof core in a fresh build directory..."
(cd "$TMP_DIR" && cabal build lib:proof-core --builddir="$TMP_DIR/baseline-build" --flags="+verify-proofs" --ghc-options="-Werror" -j)

echo "Step 2/2: Injecting Retention fail-closed violation and checking for LiquidHaskell rejection..."
MUTATED="$TMP_DIR/src-proof/Ox0/Proof/Retention.hs"
cp "$MUTATED" "$TMP_DIR/Retention.orig.hs"
sed 's/| riVisibilityFailure r[[:space:]]*= False/| riVisibilityFailure r              = True/' "$MUTATED" > "$MUTATED.tmp"
mv "$MUTATED.tmp" "$MUTATED"

if cmp -s "$TMP_DIR/Retention.orig.hs" "$MUTATED"; then
  echo "FAIL: Negative-proof mutation did not modify Retention.hs!" >&2
  exit 1
fi

STATUS=0
(cd "$TMP_DIR" && cabal build lib:proof-core --builddir="$TMP_DIR/negative-build" --flags="+verify-proofs" --ghc-options="-Werror" -j >"$TMP_DIR/mutated.log" 2>&1) || STATUS=$?

if [[ "$STATUS" -eq 0 ]]; then
  echo "FAIL: LiquidHaskell accepted a broken Retention proof!" >&2
  cat "$TMP_DIR/mutated.log" >&2
  exit 1
fi

# A compilation line for Retention and an unrelated module's UNSAFE result
# do not prove the mutation failed. Match the source location and its message.
if ! awk '
  {
    gsub(/\033\[[0-9;]*m/, "")
    if (retention && /^[[:space:]]+Liquid Type Mismatch[[:space:]]*$/) found = 1
    retention = /^(.*\/)?src-proof\/Ox0\/Proof\/Retention\.hs:[0-9]+:[0-9]+: error:/
  }
  END { exit !found }
' "$TMP_DIR/mutated.log"; then
  echo "FAIL: Build failed for an unrelated reason (no LiquidHaskell proof-rejection diagnostic for Retention.hs found)!" >&2
  cat "$TMP_DIR/mutated.log" >&2
  exit 1
fi

echo "PASS: LiquidHaskell explicitly rejected the broken Retention invariant."
