"""Read-only GitHub REST/GraphQL transport, pagination and historical search."""
from datetime import date, timedelta
from http.client import HTTPException
import json
import math
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from curation_core import CollectionError, VisibilityError, SLUG, decode_json, need, positive, utc
from curation_http import NoRedirect, read_bounded

API = "https://api.github.com"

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


def get_object(api, path, **query):
    value = api.get(path, **query)
    need(isinstance(value, dict), "invalid GitHub object response")
    return value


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
