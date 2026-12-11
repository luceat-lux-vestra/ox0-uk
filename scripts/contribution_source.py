"""External contribution evidence, including provider-authoritative closure."""
import re

import curation_core as core
import github_source as gh
import curation_rank as ranking
import repository_source as repositories
from public_source import english_title


COMMIT_SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)


def closure_repository(data, repo):
    if (not isinstance(data, dict) or not isinstance(data.get("nameWithOwner"), str) or
            data["nameWithOwner"].casefold() != repo.casefold() or
            data.get("isPrivate") is not False or data.get("visibility") != "PUBLIC"):
        raise core.VisibilityError("closure repository identity or visibility not confirmed")


def verified_fix(api, repo, issue, now, cfg):
    if issue.get("state") != "closed" or issue.get("state_reason") != "completed":
        return None
    closed = core.utc(issue.get("closed_at"))
    if not ranking.recent_outcome(closed, now, cfg):
        return None
    number = issue["number"]
    created = core.utc(issue["created_at"])
    base = "https://github.com/" + repo
    data = api.issue_closure(repo, number)
    closure_repository(data, repo)
    current = data.get("issue")
    core.need(isinstance(current, dict) and type(current.get("number")) is int and
            current["number"] == number and current.get("url") == base + "/issues/" + str(number) and
            core.utc(current.get("createdAt")) == created, "closure issue identity mismatch")
    core.need(current.get("state") == "CLOSED" and current.get("stateReason") == "COMPLETED" and
            core.utc(current.get("closedAt")) == closed, "issue closure changed during collection")
    connection = current.get("timelineItems")
    core.need(isinstance(connection, dict), "invalid closure timeline")
    events = connection.get("nodes")
    core.need(isinstance(events, list) and len(events) <= 1 and
            all(isinstance(event, dict) for event in events), "invalid closure event response")
    if not events:
        return None
    # The most recent close/reopen event must be the current closure. GitHub's
    # event timestamp can follow closedAt (observed one second in live data).
    event = events[0]
    core.need(event.get("__typename") == "ClosedEvent" and
            closed <= core.utc(event.get("createdAt")) <= now, "current closure event not confirmed")
    closer = event.get("closer")
    if closer is None:
        return None
    core.need(isinstance(closer, dict) and isinstance(closer.get("__typename"), str),
            "invalid closure identity")
    if closer["__typename"] != "PullRequest":
        # A commit/project closure does not directly identify a merged PR.
        return None
    pr_repo = closer.get("repository")
    core.need(isinstance(pr_repo, dict) and isinstance(pr_repo.get("nameWithOwner"), str),
            "invalid closure PR repository")
    if pr_repo["nameWithOwner"].casefold() != repo.casefold():
        return None
    closure_repository(pr_repo, repo)
    pr_num = closer.get("number")
    core.need(core.positive(pr_num) and closer.get("url") == base + "/pull/" + str(pr_num) and
            type(closer.get("merged")) is bool, "closure PR identity mismatch")
    if not closer["merged"]:
        return None
    merged = core.utc(closer.get("mergedAt"))
    commit = closer.get("mergeCommit")
    if commit is None:
        return None
    core.need(isinstance(commit, dict) and isinstance(commit.get("oid"), str) and
            COMMIT_SHA.fullmatch(commit["oid"]), "invalid closure merge commit")
    if not (created <= merged <= closed and ranking.recent_outcome(merged, now, cfg)):
        return None
    return {"fix_url": base + "/pull/" + str(pr_num), "merged": merged.isoformat()}




def collect_impact(api, p, now):
    cfg, owner = p["advanced"]["impact"], p["owner"]
    states, candidates, seen = {}, [], set()
    for kind in ("issue", "pr"):
        query = "author:" + owner + " is:" + kind + " is:public -user:" + owner
        for item in gh.search_history(api, query, now, p):
            repo_url = item.get("repository_url") or ""
            core.need(repo_url.startswith(gh.API + "/repos/"), "invalid external source host")
            repo = repo_url.removeprefix(gh.API + "/repos/")
            core.need(repositories.REPO.fullmatch(repo) and all(s not in {".", ".."} for s in repo.split("/")),
                    "invalid external repository source")
            if repo.split("/")[0].casefold() == owner.casefold():
                continue
            number = item.get("number")
            core.need(core.positive(number), "invalid external issue number")
            key = repo.casefold(), number
            core.need(key not in seen, "duplicate external thread")
            seen.add(key)
            if (item.get("user") or {}).get("login") != owner:
                raise core.CollectionError("external author mismatch")
            score, reasons = ranking.evidence_score(item.get("body"), cfg)
            closed = item.get("closed_at")
            recent_closed = (item.get("state") == "closed" and closed and
                             ranking.recent_outcome(core.utc(closed), now, cfg))
            if score < cfg["min_score"] and not recent_closed:
                continue
            if repo not in states:
                states[repo] = repositories.repo_meta(api, repo)
            meta = states[repo]
            if meta["fork"] or meta["archived"]:
                continue
            route = "pulls" if kind == "pr" else "issues"
            raw = gh.get_object(api, "/repos/" + repo + "/" + route + "/" + str(number))
            core.need(raw.get("number") == number and (raw.get("user") or {}).get("login") == owner and
                    (raw.get("html_url") or "").casefold() ==
                    ("https://github.com/" + repo + ("/pull/" if kind == "pr" else "/issues/") +
                     str(number)).casefold(), "external contribution identity mismatch")
            title = english_title(raw.get("title"), cfg["max_title_chars"])
            if not title:
                continue
            created = core.utc(raw.get("created_at"))
            if created > now:
                continue
            score, reasons = ranking.evidence_score(raw.get("body"), cfg)
            row = {"repo": repo, "number": number, "title": title, "created": created.isoformat(),
                   "score": score, "reasons": reasons,
                   "url": "https://github.com/" + repo + ("/pull/" if kind == "pr" else "/issues/") +
                   str(number), "kind": "report"}
            if kind == "pr":
                if raw.get("merged") is not True or not raw.get("merged_at"):
                    continue
                merged = core.utc(raw["merged_at"])
                if not ranking.recent_outcome(merged, now, cfg):
                    continue
                row.update(kind="merged_pr", outcome_at=merged.isoformat())
            else:
                fix = verified_fix(api, repo, raw, now, cfg)
                if fix:
                    row.update(kind="upstream_fix", fix=fix, outcome_at=fix["merged"])
                elif score < cfg["min_score"]:
                    continue
            candidates.append(row)
    for repo, initial in states.items():
        final = repositories.repo_meta(api, repo, initial["id"])
        if final["fork"] != initial["fork"] or final["archived"] != initial["archived"]:
            raise core.VisibilityError("upstream eligibility changed")
    return ranking.impact_rank(candidates, cfg), {"searched_threads": len(seen),
                                         "candidate_count": len(candidates)}
