#!/usr/bin/env bash
set -euo pipefail
umask 077
scratch="$(mktemp -d)"
manifest="$RUNNER_TEMP/ox0-catalog.json"
trap 'rm -rf -- "$scratch"; rm -f -- "$manifest"' EXIT
report="$scratch/report"
errors="$scratch/stderr"
if ! "$(cat "$RUNNER_TEMP/ox0-notion-executable")" \
  catalog-collision-notion ../config/curation.json "$manifest" > "$report" 2> "$errors"; then
  code="$(sed -n '1s/^FAIL: //p' "$errors")"
  statuses='transport|bad_request|unauthorized|forbidden|not_found|conflict|rate_limited|server_error|unexpected_status|invalid_json'
  if [[ "$code" =~ ^(notion_config_(disabled|missing|policy_unavailable)|notion_collision_contract_invalid|notion_inventory_invalid|notion_inventory_(schema|query)_($statuses))$ ]] &&
    cmp -s "$errors" <(printf 'FAIL: %s\n' "$code"); then
    printf 'FAIL: %s\n' "$code" >&2
  else
    printf 'FAIL: notion_unexpected_process_error\n' >&2
  fi
  exit 1
fi
if [[ -s "$errors" ]] || ! jq -ers '
  def bounded_int: type == "number" and floor == . and . >= 0 and . <= 500;
  if length == 1 then .[0] else error("expected one summary") end |
  if type == "object" and keys == ["conflicts","eligible","rows_scanned","schema"] and
    .schema == "ox0-notion-collision-counts-v1" and
    ([.eligible,.rows_scanned,.conflicts] | all(bounded_int)) and
    .eligible > 0 and .conflicts <= .eligible and .conflicts <= .rows_scanned
  then "### Private Hub collision scan (read only)\n- eligible: \(.eligible)\n- rows scanned: \(.rows_scanned)\n- conflicts: \(.conflicts)"
  else error("invalid collision summary") end
' "$report" > "$scratch/counts" 2>/dev/null; then
  printf 'FAIL: notion_unexpected_process_error\n' >&2
  exit 1
fi
cat "$scratch/counts" >> "$GITHUB_STEP_SUMMARY"
