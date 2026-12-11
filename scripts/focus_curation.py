"""Public-only GitHub activity collection and deterministic Current Focus selection.

Dry-run only. No renderer, write token, workflow, or publication side effect.
"""
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
import argparse
import json
import math
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "config" / "curation.json"
API = "https://api.github.com"
SLUG = re.compile(r"[A-Za-z0-9_.-]+", re.ASCII)

# Fixed read-only query: fetch only the latest close/reopen event and its
# provider-identified closer, not arbitrary GraphQL operations or issue text.
ISSUE_CLOSURE_QUERY = """query IssueClosure($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    nameWithOwner isPrivate visibility
    issue(number: $number) {
      number url createdAt closedAt state stateReason
      timelineItems(last: 1, itemTypes: [CLOSED_EVENT, REOPENED_EVENT]) {
        nodes {
          __typename
          ... on ClosedEvent {
            createdAt
            closer {
              __typename
              ... on PullRequest {
                number url merged mergedAt
                repository { nameWithOwner isPrivate visibility }
                mergeCommit { oid }
              }
            }
          }
        }
      }
    }
  }
}"""


class CollectionError(RuntimeError):
    """Incomplete or inconsistent source; do not publish."""


class SearchCapacityError(CollectionError):
    """A complete first-page count exceeded the supported search ceiling."""

    def __init__(self, count):
        self.count = count
        super().__init__("search total outside supported bounds")


class GitHubHTTPError(CollectionError):
    """Sanitized HTTP failure; never include response bodies or credentials."""

    def __init__(self, status, path, headers):
        self.status = status
        self.remaining = self._number(headers.get("X-RateLimit-Remaining"))
        self.reset = self._number(headers.get("X-RateLimit-Reset"))
        self.retry_after = self._number(headers.get("Retry-After"))
        resource = headers.get("X-RateLimit-Resource", "")
        self.resource = resource if resource in {"core", "search", "graphql", "code_search"} else "unknown"
        self.category = (
            "primary_rate_limit" if status in {403, 429} and self.remaining == 0 else
            "secondary_or_throttled" if status == 429 or (status == 403 and self.retry_after is not None) else
            "forbidden_unknown" if status == 403 else
            "not_found_or_inaccessible" if status == 404 else
            "authentication" if status == 401 else "http"
        )
        super().__init__(f"GitHub HTTP {status} category={self.category} path={path} "
                         f"resource={self.resource} remaining={self.remaining} "
                         f"reset={self.reset} retry_after={self.retry_after}")

    @staticmethod
    def _number(value):
        return int(value) if isinstance(value, str) and value.isdecimal() and len(value) <= 12 else None

    def delay(self, limits, now, attempt):
        if self.category == "primary_rate_limit":
            if self.reset is None:
                return None
            wait = max(1, math.ceil(self.reset - now) + 1)
            if self.retry_after is not None:
                wait = max(wait, self.retry_after)
        elif self.category == "secondary_or_throttled":
            wait = self.retry_after if self.retry_after is not None else limits["secondary_backoff_seconds"] * 2 ** attempt
        elif self.status in {500, 502, 503, 504}:
            wait = 2 ** attempt
        else:
            return None
        return wait if wait <= limits["max_rate_wait_seconds"] else None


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


def decode_json(raw, context):
    try:
        # Public network JSON and stored files use UTF-8. Retain optional
        # UTF-8 BOM handling for bytes; never guess an alternate wire encoding.
        text = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
        check_json_depth(text)
        return json.loads(text)
    except (ValueError, UnicodeError, RecursionError):
        raise CollectionError("invalid " + context + " JSON") from None


def get_object(api, path, **query):
    value = api.get(path, **query)
    need(isinstance(value, dict), "invalid GitHub object response")
    return value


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


def read_bounded(response, limit):
    """Reject incomplete fixed-length bodies, including parseable prefixes."""
    lengths = response.headers.get_all("Content-Length", [])
    need(len(lengths) <= 1, "ambiguous response length")
    declared = None
    if lengths:
        value = lengths[0].strip()
        need(re.fullmatch(r"[0-9]{1,20}", value) is not None and
             not response.headers.get("Transfer-Encoding"), "invalid response framing")
        declared = int(value)
        need(declared <= limit, "response too large")
    raw = response.read(limit + 1)
    need(len(raw) <= limit, "response too large")
    need(declared is None or len(raw) == declared, "incomplete response body")
    return raw


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    def __init__(self, policy, token=None):
        self.limits = policy["collection"]
        self.opener = build_opener(NoRedirect())
        self.headers = {"Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                        "User-Agent": "ox0-public-curation"}
        if token:
            self.headers["Authorization"] = "Bearer " + token

    def get(self, path, *, public=False, **query):
        need(path.startswith("/") and not path.startswith("//"), "invalid API path")
        url = API + path + ("?" + urlencode(query) if query else "")
        headers = {k: v for k, v in self.headers.items() if not public or k != "Authorization"}
        return self._request(url, path, headers)

    def issue_closure(self, repo, number):
        parts = repo.split("/")
        need(len(parts) == 2 and all(SLUG.fullmatch(part) and part not in {".", ".."}
                                     for part in parts) and positive(number), "invalid closure identity")
        need("Authorization" in self.headers, "public-read token required for issue closure")
        payload = json.dumps({"query": ISSUE_CLOSURE_QUERY,
                              "variables": {"owner": parts[0], "name": parts[1], "number": number}},
                             ensure_ascii=True, allow_nan=False).encode("utf-8")
        headers = {**self.headers, "Content-Type": "application/json"}
        result = self._request(API + "/graphql", "/graphql", headers, payload)
        need(isinstance(result, dict) and result.get("errors", []) == [] and
             isinstance(result.get("data"), dict), "incomplete GitHub closure query")
        repository = result["data"].get("repository")
        if not isinstance(repository, dict):
            raise VisibilityError("closure repository unavailable")
        return repository

    def _request(self, url, path, headers, data=None):
        waited = 0
        for attempt in range(self.limits["max_retries"] + 1):
            try:
                with self.opener.open(Request(url, headers=headers, data=data),
                                      timeout=self.limits["timeout_seconds"]) as response:
                    raw = read_bounded(response, self.limits["max_response_bytes"])
                    return decode_json(raw, "GitHub")
            except HTTPError as exc:
                try:
                    failure = GitHubHTTPError(exc.code, path, exc.headers)
                finally:
                    exc.close()
                delay = failure.delay(self.limits, time.time(), attempt)
                if (delay is None or attempt == self.limits["max_retries"] or
                        waited + delay > self.limits["max_rate_wait_seconds"]):
                    raise failure from None
                time.sleep(delay)
                waited += delay
            except (URLError, TimeoutError, OSError, HTTPException):
                delay = 2 ** attempt
                if (attempt == self.limits["max_retries"] or
                        waited + delay > self.limits["max_rate_wait_seconds"]):
                    raise CollectionError("GitHub transport failure") from None
                time.sleep(delay)
                waited += delay
        raise CollectionError("GitHub retry exhausted")

    def pages(self, path, *, expected=None):
        size, cap = self.limits["page_size"], self.limits["max_pages"]
        if re.fullmatch(r"/repos/[^/]+/[^/]+/pulls/[1-9][0-9]*/files", path):
            cap = self.limits["max_pr_file_pages"]
        rows = []
        for page in range(1, cap + 1):
            items = self.get(path, per_page=size, page=page)
            need(isinstance(items, list) and len(items) <= size and
                 all(isinstance(item, dict) for item in items), "invalid list page")
            rows.extend(items)
            if expected is not None:
                need(len(rows) <= expected, "list total changed")
                if len(rows) == expected:
                    return rows
            if len(items) < size:
                need(expected is None or len(rows) == expected, "incomplete list")
                return rows
        raise CollectionError("list pagination cap reached")

    def search(self, query):
        size, cap = self.limits["page_size"], self.limits["max_pages"]
        rows, ids, total = [], set(), None
        for page in range(1, cap + 1):
            data = self.get("/search/issues", q=query, per_page=size, page=page,
                            sort="created", order="asc")
            need(isinstance(data, dict) and data.get("incomplete_results") is False,
                 "incomplete search response")
            count, items = data.get("total_count"), data.get("items")
            need(type(count) is int and count >= 0, "invalid search total")
            need(total is None or total == count, "search total changed")
            if count > self.limits["max_search_results"]:
                raise SearchCapacityError(count)
            total = count
            need(isinstance(items, list) and len(items) <= size and
                 all(isinstance(item, dict) for item in items), "invalid search page")
            for item in items:
                identity = item.get("id")
                need(positive(identity) and identity not in ids, "duplicate search result")
                ids.add(identity)
                rows.append(item)
            need(len(rows) <= total, "search total exceeded")
            if len(rows) == total:
                return rows
            need(len(items) == size, "incomplete search page")
        raise CollectionError("search pagination cap reached")


def search_history(api, query, now, policy):
    """Read all history or split only an over-cap query into disjoint dates.

    The first/last ranges are open-ended. The service's reported parent count
    must match the complete partition counts; no silent loss on index churn.
    A single-day or pre-GitHub-era bucket that still exceeds the ceiling fails.
    """
    remaining = policy["collection"]["max_history_queries"]
    earliest = date(2008, 1, 1)
    tomorrow = now.date() + timedelta(days=1)

    def visit(lower, upper):
        nonlocal remaining
        need(remaining > 0, "historical search partition budget exhausted")
        remaining -= 1
        filters = (" created:>=" + lower.isoformat() if lower else "")
        filters += (" created:<" + upper.isoformat() if upper else "")
        try:
            rows = api.search(query + filters)
        except SearchCapacityError as exc:
            lo, hi = lower or earliest, upper or tomorrow
            need((hi - lo).days > 1, "historical search day exceeds capacity")
            mid = lo + timedelta(days=(hi - lo).days // 2)
            left, right = visit(lower, mid), visit(mid, upper)
            need(len(left) + len(right) == exc.count, "historical search total changed")
            return left + right
        need(isinstance(rows, list) and all(isinstance(row, dict) for row in rows),
             "invalid historical search results")
        if lower or upper:
            for row in rows:
                day = utc(row.get("created_at")).date()
                need((lower is None or day >= lower) and (upper is None or day < upper),
                     "historical search partition returned out-of-range item")
        return rows

    rows = visit(None, None)
    ids = set()
    for row in rows:
        identity = row.get("id")
        need(positive(identity) and identity not in ids, "duplicate historical search result")
        ids.add(identity)
    return rows


@dataclass(frozen=True)
class Activity:
    repo: int
    family: int
    source: str
    number: int
    kind: str
    at: str
    url: str


def classify(title, paths, policy, role):
    c = policy["classification"]
    matches = lambda key, value: re.search(c[key], value, re.IGNORECASE) is not None
    if matches("noise_title", title):
        return None
    useful = [path for path in paths if not matches("excluded_path", path)]
    proof = [path for path in useful if matches("proof_path", path)]
    if role == "product" and any(matches("product_path", path) and path not in proof
                                 for path in useful):
        return "merged"
    if (proof or (role == "support" and any(matches("support_path", path) for path in useful))) \
            and matches("proof_title", title) and not matches("proof_noise_title", title):
        return "proof"
    return None


def metadata(api, policy, row):
    # Same narrowly scoped public-read credential as the activity collector.
    # Explicit visibility and immutable identity, not anonymous transport, gate access.
    data = api.get("/repos/" + policy["owner"] + "/" + row["name"])
    if (not isinstance(data, dict) or type(data.get("id")) is not int or
            data["id"] != row["id"] or not isinstance(data.get("full_name"), str) or
            data["full_name"].casefold() != (policy["owner"] + "/" + row["name"]).casefold()):
        raise VisibilityError("repository identity changed")
    if data.get("visibility") != "public" or data.get("private") is not False:
        raise VisibilityError("catalogued repository is no longer confirmed public")
    need(type(data.get("archived")) is bool and type(data.get("fork")) is bool,
         "missing repository eligibility metadata")
    branch = data.get("default_branch")
    need(isinstance(branch, str) and branch, "missing default branch")
    return (not data["archived"] and not data["fork"], branch)


@dataclass(frozen=True)
class StableRelease:
    identity: int
    published: datetime
    tag: object


class ReleaseEvidence:
    """One collection's complete, normalized stable-release observations.

    The caller must independently verify repository eligibility before and after
    using this evidence. No repository metadata, failed fetches or raw bodies
    are cached, and this object is never restored from persisted state.
    """
    def __init__(self, api):
        self.api = api
        self._observations = {}

    def get(self, repository_id, repo):
        need(positive(repository_id), "invalid release repository identity")
        key = (repository_id, repo)
        if key not in self._observations:
            rows = self.api.pages("/repos/" + repo + "/releases")
            stable, seen = [], set()
            for row in rows:
                identity = row.get("id")
                need(positive(identity) and identity not in seen, "duplicate release identity")
                seen.add(identity)
                if row.get("draft") is not False or row.get("prerelease") is not False:
                    continue
                tag = row.get("tag_name")
                stable.append(StableRelease(identity, utc(row.get("published_at")),
                                            tag if isinstance(tag, str) else None))
            self._observations[key] = tuple(stable)
        return self._observations[key]

    def clear(self):
        self._observations.clear()


def collect(api, policy, as_of, releases=None):
    if releases is None:
        releases = ReleaseEvidence(api)
    start = as_of - timedelta(days=policy["focus"]["lookback_days"])
    since = start.date().isoformat()
    owner = policy["owner"]
    rows = {row["id"]: row for row in policy["projects"] if row["focus"]}
    states = {identity: metadata(api, policy, row) for identity, row in rows.items()}
    eligible = {identity for identity, row in rows.items()
                if row["role"] == "product" and states[identity][0]}
    events, coverage = [], {str(identity): {"eligible": state[0], "default_branch": state[1]}
                            for identity, state in states.items()}
    for identity, row in sorted(rows.items()):
        if not states[identity][0] or row["family"] not in eligible:
            continue
        repo = owner + "/" + row["name"]
        root = "/repos/" + repo
        base = states[identity][1]
        seen = set()
        counts = {"merged_search": 0, "open_search": 0, "releases": 0, "classified": 0}
        for mode, query in (("merged", "is:merged merged:>=" + since),
                            ("open", "is:open created:>=" + since)):
            items = api.search("repo:" + repo + " is:pr is:public author:" + owner + " " + query)
            counts[mode + "_search"] = len(items)
            for item in items:
                number = item.get("number")
                need(positive(number) and number not in seen, "duplicate PR across queries")
                seen.add(number)
                need("pull_request" in item, "search returned non-PR")
                pr = get_object(api, root + "/pulls/" + str(number))
                need(item.get("repository_url") == API + root and positive(pr.get("id")) and
                     pr.get("number") == number and
                     pr.get("base", {}).get("repo", {}).get("id") == identity and
                     pr.get("user", {}).get("login") == owner, "PR identity mismatch")
                stamp = pr.get("merged_at") if mode == "merged" else pr.get("created_at")
                need(bool(stamp) and ((mode == "merged" and pr.get("state") == "closed" and
                     pr.get("merged") is True) or
                     (pr.get("state") == "open" and not pr.get("merged_at"))),
                     "PR state changed during collection")
                at = utc(stamp)
                if not start <= at <= as_of or pr["base"]["ref"] != base:
                    continue
                if mode == "open" and pr.get("draft") is not False:
                    continue
                title = pr.get("title")
                need(isinstance(title, str), "missing PR title")
                if re.search(policy["classification"]["noise_title"], title, re.IGNORECASE):
                    continue
                count = pr.get("changed_files")
                need(type(count) is int and 0 <= count <= policy["collection"]["max_pr_files"],
                     "PR file count outside supported bounds")
                files = api.pages(root + "/pulls/" + str(number) + "/files", expected=count)
                paths = [file.get("filename") for file in files]
                need(all(isinstance(path, str) and path for path in paths) and
                     len(set(paths)) == len(paths), "invalid PR file list")
                kind = classify(title, paths, policy, row["role"])
                if kind:
                    events.append(Activity(identity, row["family"], "pr", number,
                                           kind if mode == "merged" else "open",
                                           at.isoformat(), "https://github.com/" + repo +
                                           "/pull/" + str(number)))
                    counts["classified"] += 1
        if row["role"] == "product":
            for release in releases.get(identity, repo):
                at = release.published
                if start <= at <= as_of:
                    tag = release.tag
                    need(isinstance(tag, str) and tag, "missing release tag")
                    from urllib.parse import quote
                    events.append(Activity(identity, row["family"], "release", release.identity, "release",
                                           at.isoformat(), "https://github.com/" + repo +
                                           "/releases/tag/" + quote(tag, safe="")))
                    counts["releases"] += 1
        coverage[str(identity)].update(counts)
    for identity, row in rows.items():
        if metadata(api, policy, row) != states[identity]:
            raise VisibilityError("repository eligibility changed during collection")
    return eligible, events, coverage


def rank(policy, eligible, events, as_of):
    f = policy["focus"]
    start = as_of - timedelta(days=f["lookback_days"])
    catalogue = {row["id"]: row for row in policy["projects"] if row["focus"]}
    need(eligible <= {identity for identity, row in catalogue.items()
                      if row["role"] == "product"}, "invalid eligible family")
    grouped = {identity: [] for identity in eligible}
    seen = {}
    for event in events:
        row = catalogue.get(event.repo)
        need(row and row["family"] == event.family and event.kind in f["weights"] and
             event.source == ("release" if event.kind == "release" else "pr") and
             positive(event.number), "invalid activity evidence")
        key = event.repo, event.source, event.number
        need(key not in seen or seen[key] == event, "conflicting activity identity")
        if key in seen:
            continue
        seen[key] = event
        if event.family in eligible and start <= utc(event.at) <= as_of:
            grouped[event.family].append(event)
    result = []
    for identity, group in grouped.items():
        completed = [event for event in group if event.kind != "open"]
        if len(completed) < f["minimum_completed"] or (
                as_of - max(utc(event.at) for event in completed)
                > timedelta(days=f["recent_days"])):
            continue
        opens = sorted((event for event in group if event.kind == "open"),
                       key=lambda e: (utc(e.at), e.repo, e.number), reverse=True)
        accepted = completed + opens[:f["open_limit"]]
        daily = {}
        for event in accepted:
            day = utc(event.at).date()
            daily[day] = daily.get(day, 0) + f["weights"][event.kind]
        completed_days = {utc(event.at).date() for event in completed}
        decay = lambda day: 2 ** (-(as_of.date() - day).days / f["half_life_days"])
        score = sum(math.log1p(min(f["daily_cap"], points)) * decay(day)
                    for day, points in sorted(daily.items()))
        score += f["active_day_weight"] * sum(decay(day) for day in sorted(completed_days))
        evidence = sorted(accepted, key=lambda e: (utc(e.at), e.repo, e.source, e.number),
                          reverse=True)
        result.append({"family": identity, "score": score, "completed": len(completed),
                       "active_days": len(completed_days), "evidence": [asdict(e) for e in evidence]})
    return sorted(result, key=lambda row: (-row["score"], row["family"]))


def select(policy, ranked, as_of, previous=None):
    f = policy["focus"]
    need(previous is None or isinstance(previous, dict), "invalid previous state")
    scores = {row["family"]: row["score"] for row in ranked}
    order = list(scores)
    today = as_of.date().isoformat()
    old = previous or {"selected": [], "challenge": None, "date": None}
    need(isinstance(old.get("selected"), list) and
         all(positive(x) for x in old["selected"]) and
         len(set(old["selected"])) == len(old["selected"]) <= f["slots"],
         "invalid previous selection")
    old_date = old.get("date")
    need(old_date is None or (isinstance(old_date, str) and
         utc(old_date + "T00:00:00Z").date().isoformat() == old_date <= today),
         "invalid previous observation date")
    chosen = [identity for identity in old["selected"] if identity in scores]
    for identity in order:
        if len(chosen) < f["slots"] and identity not in chosen:
            chosen.append(identity)
    challenger = next((identity for identity in order if identity not in chosen), None)
    challenge = None
    if chosen and challenger is not None and len(chosen) == f["slots"]:
        weak = min(chosen, key=lambda identity: (scores[identity], -identity))
        if scores[challenger] > scores[weak] * (1 + f["switch_margin"]):
            prior = old.get("challenge")
            count = 1
            if isinstance(prior, dict) and prior.get("challenger") == challenger and \
                    prior.get("incumbent") == weak:
                need(positive(prior.get("count")) and prior["count"] < f["confirm_days"] and
                     old_date is not None, "invalid challenge state")
                count = prior["count"] + int(old_date != today)
            if count >= f["confirm_days"]:
                chosen.remove(weak)
                chosen.append(challenger)
            else:
                challenge = {"challenger": challenger, "incumbent": weak, "count": count}
    chosen.sort(key=lambda identity: (-scores[identity], identity))
    return {"selected": chosen, "challenge": challenge, "date": today}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", type=Path, default=POLICY)
    parser.add_argument("--as-of", help="UTC observation time; defaults to now")
    parser.add_argument("--previous", type=Path, help="prior dry-run selection JSON")
    args = parser.parse_args()
    try:
        p = policy_load(args.policy)
        now = utc(args.as_of) if args.as_of else datetime.now(timezone.utc)
        previous = decode_json(args.previous.read_text(encoding="utf-8"), "previous selection") if args.previous else None
        if isinstance(previous, dict) and "selection" in previous:
            need(type(previous.get("schema")) is int and previous["schema"] == p["schema"],
                 "prior snapshot schema mismatch")
            previous = previous["selection"]
        eligible, events, coverage = collect(GitHub(p, os.getenv("GITHUB_TOKEN")), p, now)
        ranked = rank(p, eligible, events, now)
        selection = select(p, ranked, now, previous)
        print(json.dumps({"schema": p["schema"], "as_of": now.isoformat(),
                          "eligible_families": sorted(eligible), "coverage": coverage,
                          "ranked": ranked, "selection": selection},
                         indent=2, sort_keys=True, allow_nan=False))
    except (CollectionError, ValueError, TypeError, KeyError, AttributeError, OSError, re.error) as exc:
        raise SystemExit("Curation dry-run failed: " + str(exc) if isinstance(exc, CollectionError)
                         else "Curation dry-run failed: invalid configuration or source data") from None


if __name__ == "__main__":
    main()
