"""Public GitHub repository identity and run-scoped release evidence."""
from dataclasses import dataclass
from datetime import datetime
import re

import curation_core as core
from github_source import GitHubHTTPError
from curation_core import need, positive, utc


REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", re.ASCII)


def repo_meta(api, repo, expected=None):
    core.need(REPO.fullmatch(repo) and all(s not in {".", ".."} for s in repo.split("/")),
            "invalid repository slug")
    # The caller supplies only a site-scoped read-only/public-read credential.
    # Public eligibility is checked on the actual metadata before any detail reads.
    try:
        data = api.get("/repos/" + repo)
    except GitHubHTTPError as exc:
        if exc.status == 404:
            raise core.VisibilityError("repository identity not confirmed") from exc
        raise
    if (not isinstance(data, dict) or not core.positive(data.get("id")) or
            not isinstance(data.get("full_name"), str) or
            data["full_name"].casefold() != repo.casefold()):
        raise core.VisibilityError("repository identity mismatch")
    if expected is not None and data["id"] != expected:
        raise core.VisibilityError("repository ID changed")
    if data.get("private") is not False or data.get("visibility") != "public":
        raise core.VisibilityError("repository no longer confirmed public")
    core.need(type(data.get("fork")) is bool and type(data.get("archived")) is bool,
            "missing public repository metadata")
    return data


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
                need(type(row.get("draft")) is bool and type(row.get("prerelease")) is bool,
                     "invalid release flags")
                if row["draft"] or row["prerelease"]:
                    continue
                tag = row.get("tag_name")
                stable.append(StableRelease(identity, utc(row.get("published_at")),
                                            tag if isinstance(tag, str) else None))
            self._observations[key] = tuple(stable)
        return self._observations[key]

    def clear(self):
        self._observations.clear()
