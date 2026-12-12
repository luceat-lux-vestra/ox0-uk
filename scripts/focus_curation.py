"""Public-only GitHub activity collection and deterministic Current Focus CLI.

Dry-run only. No renderer, write token, workflow, or publication side effect.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import argparse
import json
import os
from pathlib import Path
import re
from urllib.parse import quote

from curation_core import (POLICY, CollectionError, VisibilityError, decode_json,
                           need, policy_load, positive, read_bounded_file, utc)
from github_source import API, GitHub, get_object
from curation_rank import focus_rank, focus_select
from repository_source import ReleaseEvidence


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
                    events.append(Activity(identity, row["family"], "release", release.identity, "release",
                                           at.isoformat(), "https://github.com/" + repo +
                                           "/releases/tag/" + quote(tag, safe="")))
                    counts["releases"] += 1
        coverage[str(identity)].update(counts)
    for identity, row in rows.items():
        if metadata(api, policy, row) != states[identity]:
            raise VisibilityError("repository eligibility changed during collection")
    return eligible, events, coverage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", type=Path, default=POLICY)
    parser.add_argument("--as-of", help="UTC observation time; defaults to now")
    parser.add_argument("--previous", type=Path, help="prior dry-run selection JSON")
    args = parser.parse_args()
    try:
        p = policy_load(args.policy)
        now = utc(args.as_of) if args.as_of else datetime.now(timezone.utc)
        # The Focus diagnostic can include complete ranked evidence, so use
        # the larger configured response cap rather than the preview-state cap.
        limit = p["collection"]["max_response_bytes"]
        previous = (decode_json(read_bounded_file(args.previous, limit, "previous selection"),
                                "previous selection") if args.previous else None)
        if isinstance(previous, dict) and "selection" in previous:
            need(type(previous.get("schema")) is int and previous["schema"] == p["schema"],
                 "prior snapshot schema mismatch")
            previous = previous["selection"]
        eligible, events, coverage = collect(GitHub(p, os.getenv("GITHUB_TOKEN")), p, now)
        ranked = focus_rank(p, eligible, events, now)
        selection = focus_select(p, ranked, now, previous)
        output = json.dumps({"schema": p["schema"], "as_of": now.isoformat(),
                             "eligible_families": sorted(eligible), "coverage": coverage,
                             "ranked": ranked, "selection": selection},
                            indent=2, sort_keys=True, allow_nan=False, ensure_ascii=True)
        # Leave room for stdout's newline even on platforms using CRLF.
        need(len(output.encode("ascii")) + len(os.linesep) <= limit, "Focus diagnostic size exceeded")
        print(output)
    except (CollectionError, ValueError, TypeError, KeyError, AttributeError, OSError, re.error) as exc:
        raise SystemExit("Curation dry-run failed: " + str(exc) if isinstance(exc, CollectionError)
                         else "Curation dry-run failed: invalid configuration or source data") from None


if __name__ == "__main__":
    main()
