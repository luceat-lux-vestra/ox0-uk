"""Shared curation data contracts, configuration and bounded JSON decoding."""
from datetime import datetime, timezone
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "config" / "curation.json"
SLUG = re.compile(r"[A-Za-z0-9_.-]+", re.ASCII)


class CollectionError(RuntimeError):
    """Incomplete or inconsistent source; do not publish."""


class VisibilityError(CollectionError):
    """Eligibility changed during collection; never reuse that content blindly."""


def need(condition, message):
    if not condition:
        raise CollectionError(message)


# Narrow external-data processing failures, not a catch-all for arbitrary
# programmer errors, interruption, or resource exhaustion.
DATA_ERRORS = (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError)


# Input format contract, not a ranking parameter or interpreter recursion limit.
# All consumed source schemas are shallow; 64 container levels allow ample
# schema evolution while bounding work before the JSON parser is entered.
MAX_JSON_DEPTH = 64


def check_json_depth(text):
    """Linear, string-aware container scan; json.loads owns syntax validation."""
    depth = 0
    in_string = escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise ValueError("JSON nesting limit exceeded")
        elif char in "]}":
            depth -= 1
            if depth < 0:
                raise ValueError("unmatched JSON container")


def read_bounded_file(path, limit, context):
    """Bound actual bytes read rather than relying only on a prior stat."""
    need(positive(limit) and path.is_file() and not path.is_symlink(),
         "invalid " + context + " file")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    need(len(data) <= limit, context + " size exceeded")
    return data


def decode_json(raw, context):
    try:
        # Public network JSON and stored files use UTF-8. Retain optional
        # UTF-8 BOM handling for bytes; never guess an alternate wire encoding.
        text = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
        check_json_depth(text)
        return json.loads(text)
    except (ValueError, UnicodeError, RecursionError):
        raise CollectionError("invalid " + context + " JSON") from None


def utc(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        need(result.tzinfo is not None, "timezone required")
        return result.astimezone(timezone.utc)
    except (AttributeError, ValueError, TypeError, OverflowError) as exc:
        raise CollectionError("invalid timestamp") from exc


def positive(value):
    return type(value) is int and value > 0


def policy_load(path=POLICY):
    p = decode_json(Path(path).read_text(encoding="utf-8"), "policy")
    need(type(p["schema"]) is int and p["schema"] == 1 and SLUG.fullmatch(p["owner"]) and
         p["owner"] not in {".", ".."}, "unsupported policy")
    f, c = p["focus"], p["collection"]
    for key in ("slots", "lookback_days", "half_life_days", "recent_days",
                "minimum_completed", "daily_cap", "open_limit", "confirm_days"):
        need(positive(f[key]), "invalid focus setting: " + key)
    need(f["recent_days"] <= f["lookback_days"], "invalid recency window")
    need(0 <= f["switch_margin"] < 1 and 0 <= f["active_day_weight"] <= 1,
         "invalid ranking margin")
    need(set(f["weights"]) == {"merged", "proof", "release", "open"} and
         all(positive(v) for v in f["weights"].values()), "invalid activity weights")
    for key in ("page_size", "max_pages", "max_search_results", "max_pr_files",
                "timeout_seconds", "max_response_bytes", "max_retries",
                "max_rate_wait_seconds", "secondary_backoff_seconds", "max_pr_file_pages",
                "max_history_queries"):
        need(positive(c[key]), "invalid collection setting: " + key)
    need(c["page_size"] <= 100 and c["max_search_results"] <= 1000 and
         c["max_pr_files"] <= 3000 and c["max_history_queries"] <= 128,
         "GitHub pagination bounds exceeded")
    need(c["max_pr_file_pages"] * c["page_size"] >= c["max_pr_files"],
         "PR-file pagination budget too small")
    need(c["max_pages"] * c["page_size"] >= c["max_search_results"],
         "search pagination budget too small")
    for pattern in p["classification"].values():
        re.compile(pattern, re.IGNORECASE)
    rows = p["projects"]
    ids = {row["id"]: row for row in rows}
    need(len(ids) == len(rows) and
         len({row["name"].casefold() for row in rows}) == len(rows),
         "duplicate project identity")
    for row in rows:
        need(positive(row["id"]) and SLUG.fullmatch(row["name"]) and
             row["name"] not in {".", ".."} and type(row["focus"]) is bool and
             row["role"] in {"product", "support"}, "invalid project catalogue")
        parent = ids.get(row["family"])
        need(parent and parent["role"] == "product" and parent["family"] == parent["id"],
             "invalid family parent")
        need((row["role"] == "product") == (row["id"] == row["family"]),
             "invalid project role")
    return p
