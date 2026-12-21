#!/usr/bin/env bash
set -euo pipefail
wrap="$(cd "$(dirname "$0")" && pwd)/notion-collision-read.sh"
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
export RUNNER_TEMP="$tmp" GITHUB_STEP_SUMMARY="$tmp/summary"
cat >"$tmp/fixture" <<'SH'
#!/usr/bin/env bash
set -eu
test "$1" = catalog-collision-notion
test -f "$3"
case "$MODE" in
  good) printf '%s\n' '{"schema":"ox0-notion-collision-counts-v1","eligible":4,"rows_scanned":2,"conflicts":1}' ;;
  extra) printf '%s\n' '{"schema":"ox0-notion-collision-counts-v1","eligible":4,"rows_scanned":2,"conflicts":1,"hidden":"fixture-private"}' ;;
  bounds) printf '%s\n' '{"schema":"ox0-notion-collision-counts-v1","eligible":4,"rows_scanned":2,"conflicts":3}' ;;
  mixed) printf '%s\n' '{"schema":"ox0-notion-collision-counts-v1","eligible":4,"rows_scanned":2,"conflicts":1}' '{}' ;;
  unauthorized) printf '%s\n' 'fixture-private' ; printf '%s\n' 'FAIL: notion_inventory_query_unauthorized' >&2 ; exit 1 ;;
  noisy) printf '%s\n' 'FAIL: notion_inventory_query_unauthorized' 'fixture-private' >&2 ; exit 1 ;;
  *) exit 99 ;;
esac
SH
chmod +x "$tmp/fixture"
printf '%s\n' "$tmp/fixture" > "$tmp/ox0-notion-executable"
for mode in good extra bounds mixed unauthorized noisy; do
  : >"$tmp/ox0-catalog.json"
  rm -f -- "$GITHUB_STEP_SUMMARY"
  if MODE="$mode" bash "$wrap" >"$tmp/out" 2>"$tmp/err"; then
    test "$mode" = good
    grep -qx -- '- eligible: 4' "$GITHUB_STEP_SUMMARY"
    grep -qx -- '- rows scanned: 2' "$GITHUB_STEP_SUMMARY"
    grep -qx -- '- conflicts: 1' "$GITHUB_STEP_SUMMARY"
  else
    test "$mode" != good
    test ! -e "$GITHUB_STEP_SUMMARY"
    if test "$mode" = unauthorized; then expected=notion_inventory_query_unauthorized
    else expected=notion_unexpected_process_error; fi
    printf 'FAIL: %s\n' "$expected" | cmp -s - "$tmp/err"
  fi
  test ! -s "$tmp/out"
  test ! -e "$tmp/ox0-catalog.json"
done
printf '%s\n' 'PASS: aggregate-only collision wrapper, six synthetic modes'
