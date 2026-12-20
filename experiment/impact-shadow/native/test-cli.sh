#!/usr/bin/env bash
set -euo pipefail
bin="${1:?pass the native Impact verifier executable}"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
now=2026-12-20T10:00:00Z
prior=2026-12-19T10:00:00Z
for preset in 1d 7d 15d 30d 1h 720h; do
  "$bin" due "$preset" "$now" - | jq -e '.due == true' >/dev/null
done
"$bin" due '' "$now" "$prior" | jq -e '.due and .interval == "1d"' >/dev/null
"$bin" due 7d "$now" "$prior" | jq -e '.due == false' >/dev/null
"$bin" due off "$now" - | jq -e '.due == false' >/dev/null
for bad in 0h 721h 01h 3d; do
  if "$bin" due "$bad" "$now" - >/dev/null 2>&1; then exit 1; fi
done
url=https://github.com/example/demo/issues/1
view=github-public-issue-body-v1
body='한글: Measured duration was 12 ms.'
quote='Measured duration was 12 ms.'
hash="$(printf '%s' "$body" | shasum -a 256 | cut -d' ' -f1)"
jq -nc --arg url "$url" --arg body "$body" --arg view "$view" '{url:$url,body:$body,view:$view}' > "$tmp/source"
jq -nc --arg url "$url" --arg view "$view" --arg hash "$hash" --arg quote "$quote" '
  {id:$url,body_sha256:$hash,view:$view,model:"fixture",signals:[{signal:"measurement",quote:$quote}]}' > "$tmp/model"
"$bin" verify fixture "$tmp/source" "$tmp/model" > "$tmp/result"
jq -e '.signals.measurement.start == 4 and (.signals.measurement.quote_sha256|length) == 64 and (has("quote")|not)' "$tmp/result" >/dev/null
jq '.signals = []' "$tmp/model" > "$tmp/empty"
"$bin" verify fixture "$tmp/source" "$tmp/empty" | jq -e '.signals == {}' >/dev/null
for edit in '.signals[0].quote = "Invented result text"' '.signals += .signals' '.signals[0].signal = "invented"' '.body_sha256 = "different"' '.model = "different"'; do
  jq "$edit" "$tmp/model" > "$tmp/bad"
  if "$bin" verify fixture "$tmp/source" "$tmp/bad" >/dev/null 2>&1; then exit 1; fi
done
printf '%s\n' 'PASS: Haskell cadence, exact source binding, Unicode quote offsets, closed flags, empty result vs rejection'
origin="$tmp/origin"
jq -nc '{repository:"luceat-lux-vestra/ox0-uk",workflow:".github/workflows/impact-classify.yml",ref:"refs/heads/main",run_id:"42",run_attempt:"1",sha:"0123456789abcdef0123456789abcdef01234567"}' > "$origin"
worker="$(dirname "$0")/mock-worker.sh"
bash "$worker" "$bin" ok "$tmp/source" "$tmp/model" "$origin" "$now" "$tmp/published"
meta="$tmp/published/manifest.json"
result="$tmp/published/result.json"
"$bin" verify-lineage "$now" "$origin" "$meta" "$result" "$tmp/source" fixture |
  jq -e '.lineage_verified and .source_verified' >/dev/null

must_fail() { if "$@" >/dev/null 2>&1; then exit 1; fi; }
for bad in '.ref = "refs/heads/other"' '.run_id = "43"' '.run_attempt = "2"' '.workflow = "elsewhere.yml"'; do
  jq "$bad" "$origin" > "$tmp/bad-origin"
  must_fail "$bin" verify-lineage "$now" "$tmp/bad-origin" "$meta" "$result" "$tmp/source" fixture
done
must_fail "$bin" verify-lineage 2027-01-21T10:00:00Z "$origin" "$meta" "$result" "$tmp/source" fixture
must_fail "$bin" verify-lineage "$prior" "$origin" "$meta" "$result" "$tmp/source" fixture
jq '.body += " Changed upstream."' "$tmp/source" > "$tmp/edited-source"
must_fail "$bin" verify-lineage "$now" "$origin" "$meta" "$result" "$tmp/edited-source" fixture
jq '.signals.measurement.start += 1' "$result" > "$tmp/bad-span"
must_fail "$bin" verify-lineage "$now" "$origin" "$meta" "$tmp/bad-span" "$tmp/source" fixture
"$bin" manifest "$now" "$origin" "$tmp/bad-span" > "$tmp/bound-bad-span"
must_fail "$bin" verify-lineage "$now" "$origin" "$tmp/bound-bad-span" "$tmp/bad-span" "$tmp/source" fixture
for mode in malformed timeout; do
  must_fail bash "$worker" "$bin" "$mode" "$tmp/source" "$tmp/model" "$origin" "$now" "$tmp/unknown"
  [[ ! -e "$tmp/unknown" ]]
done
printf '%s\n' 'PASS: isolated mocked worker, rejected provenance/TTL/digest/span changes, and no result after provider failure'
