#!/usr/bin/env bash
# Record the resolved toolchain and dependency inputs without publishing build paths.
set -euo pipefail
printf 'Stackage snapshot: %s (fallback=%s)\n' "${STK_SNAPSHOT:?}" "${STK_FALLBACK:?}"
ghc_version="$(ghc --numeric-version)"
printf 'GHC: %s\n' "$ghc_version"
cabal_version="$(cabal --numeric-version)"
printf 'Cabal: %s\n' "$cabal_version"
z3_version="$(z3 --version)"
printf 'Z3: %s\n' "$z3_version"
for input in curation/cabal.project.freeze curation/dist-newstyle/cache/plan.json; do
  test -s "$input"
  shasum -a 256 "$input"
done
