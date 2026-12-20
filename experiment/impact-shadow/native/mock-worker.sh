#!/usr/bin/env bash
# Offline dedicated-worker fixture. No provider/network or GitHub writes.
set -euo pipefail
bin="${1:?verifier}"
mode="${2:?fake provider mode: ok, timeout, malformed}"
source="${3:?trusted input}"
reply="${4:?mock reply}"
origin="${5:?trusted caller fixture}"
now="${6:?fixture UTC timestamp}"
output="${7:?a new output directory}"
[[ ! -e "$output" ]]
tmp="$(mktemp -d "${output}.tmp.XXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT

case "$mode" in
  ok) cp -- "$reply" "$tmp/prediction.json" ;;
  timeout) exit 1 ;;
  malformed) printf '%s\n' '{"incomplete":true' > "$tmp/prediction.json" ;;
  *) exit 1 ;;
esac

"$bin" verify fixture "$source" "$tmp/prediction.json" > "$tmp/result.json"
rm -- "$tmp/prediction.json"
"$bin" manifest "$now" "$origin" "$tmp/result.json" > "$tmp/manifest.json"
"$bin" verify-lineage "$now" "$origin" "$tmp/manifest.json" "$tmp/result.json" "$source" fixture >/dev/null
mv -- "$tmp" "$output"
