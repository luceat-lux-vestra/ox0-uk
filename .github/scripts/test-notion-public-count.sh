#!/usr/bin/env bash
set -euo pipefail
wrap="$(cd "$(dirname "$0")" && pwd)/notion-public-count.sh"
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
export RUNNER_TEMP="$tmp" GITHUB_STEP_SUMMARY="$tmp/summary"
cat >"$tmp/fixture" <<'SH'
#!/usr/bin/env bash
set -eu
test "$1" = catalog-public-count-notion
test -f "$3"
case "$MODE" in
  good) printf '%s\n' '{"schema":"ox0-notion-public-inventory-counts-v1","eligible":13,"rows_scanned":2,"claims_requiring_provenance":1}' ;;
  empty) printf '%s\n' '{"schema":"ox0-notion-public-inventory-counts-v1","eligible":13,"rows_scanned":0,"claims_requiring_provenance":0}' ;;
  extra) printf '%s\n' '{"schema":"ox0-notion-public-inventory-counts-v1","eligible":13,"rows_scanned":1,"claims_requiring_provenance":1,"target":"fixture-private"}' ;;
  bounds) printf '%s\n' '{"schema":"ox0-notion-public-inventory-counts-v1","eligible":13,"rows_scanned":1,"claims_requiring_provenance":2}' ;;
  fractional) printf '%s\n' '{"schema":"ox0-notion-public-inventory-counts-v1","eligible":2.5,"rows_scanned":1,"claims_requiring_provenance":0}' ;;
  zero) printf '%s\n' '{"schema":"ox0-notion-public-inventory-counts-v1","eligible":0,"rows_scanned":0,"claims_requiring_provenance":0}' ;;
  mixed) printf '%s\n' '{"schema":"ox0-notion-public-inventory-counts-v1","eligible":13,"rows_scanned":2,"claims_requiring_provenance":1}' '{}' ;;
  unauthorized) printf '%s\n' 'fixture-private'; printf '%s\n' 'FAIL: notion_public_claims_query_unauthorized' >&2; exit 1 ;;
  drift) printf '%s\n' 'FAIL: notion_public_claims_not_stable' >&2; exit 1 ;;
  noisy) printf '%s\n' 'FAIL: notion_public_claims_query_unauthorized' 'fixture-private' >&2; exit 1 ;;
  *) exit 99 ;;
esac
SH
chmod +x "$tmp/fixture"
printf '%s\n' "$tmp/fixture" > "$tmp/ox0-notion-executable"
for mode in good empty extra bounds fractional zero mixed unauthorized drift noisy; do
  : >"$tmp/ox0-catalog.json"
  rm -f -- "$GITHUB_STEP_SUMMARY"
  if MODE="$mode" bash "$wrap" >"$tmp/out" 2>"$tmp/err"; then
    case "$mode" in
      good) rows=2; claims=1 ;;
      empty) rows=0; claims=0 ;;
      *) exit 1 ;;
    esac
    printf '### Public catalog and Notion inventory (read only)\n- eligible public projects: 13\n- rows scanned: %s\n- existing claims requiring ownership verification: %s\n' "$rows" "$claims" |
      cmp -s - "$GITHUB_STEP_SUMMARY"
    test ! -s "$tmp/err"
  else
    test "$mode" != good && test "$mode" != empty
    test ! -e "$GITHUB_STEP_SUMMARY"
    case "$mode" in
      unauthorized) expected=notion_public_claims_query_unauthorized ;;
      drift) expected=notion_public_claims_not_stable ;;
      *) expected=notion_unexpected_process_error ;;
    esac
    printf 'FAIL: %s\n' "$expected" | cmp -s - "$tmp/err"
  fi
  test ! -s "$tmp/out"
  test ! -e "$tmp/ox0-catalog.json"
done
printf '%s\n' 'PASS: aggregate-only public inventory wrapper, ten synthetic modes'
