"""Featured portfolio evidence: verified releases, documentation and distribution."""
import curation_core as core
import github_source as gh
import curation_rank as ranking
import repository_source as repositories
from public_source import FeedClient
from marketplace import collect_marketplace


def collect_featured(api, p, now, focus=(), marketplace_client=None, releases=None):
    candidates = []
    if releases is None:
        releases = repositories.ReleaseEvidence(api)
    marketplace_client = marketplace_client or FeedClient(p)
    for row in p["projects"]:
        if not row["featured"]:
            continue
        repo = p["owner"] + "/" + row["name"]
        meta = repositories.repo_meta(api, repo, row["id"])
        if meta["fork"] or meta["archived"]:
            continue
        # Editorial descriptions come from reviewed catalogue, not arbitrary repo text.
        # README presence is an explicit documentation signal, not a quality assessment.
        # GitHub readme 404 is not distinguishable from a transport/permission failure
        # in the shared transport; do not convert it into a zero-quality metric.
        readme = gh.get_object(api, "/repos/" + repo + "/readme")
        size = readme.get("size")
        core.need(type(size) is int and size >= 0, "documentation evidence unavailable")
        if size == 0:
            continue
        stable = [release.published for release in releases.get(row["id"], repo)
                  if release.published <= now]
        marketplace = collect_marketplace(marketplace_client, p, row["marketplace_xml_id"], row["marketplace_id"], now) if row.get("marketplace_xml_id") else None
        final = repositories.repo_meta(api, repo, row["id"])
        if final["fork"] != meta["fork"] or final["archived"] != meta["archived"]:
            raise core.VisibilityError("portfolio eligibility changed")
        candidates.append({"id": row["id"], "name": row["display_name"],
                           "description": row["description"], "url": "https://github.com/" + repo,
                           "documented": True, "stable_release": bool(stable), "marketplace": marketplace,
                           "stars": final.get("stargazers_count"),
                           "latest_release": max(stable).isoformat() if stable else None})
    selected = ranking.featured_rank(p, candidates, focus)
    for row in selected:
        meta = repositories.repo_meta(api, row["url"].removeprefix("https://github.com/"), row["id"])
        if meta["fork"] or meta["archived"]:
            raise core.VisibilityError("selected portfolio eligibility changed")
    return selected
