"""Public Blog locale catalogue; not an article publication authority."""
import base64
import re
from urllib.parse import quote

import curation_core as core
import github_source as gh


def collect_locales(api, policy, source, repo_meta):
    c = source["locale_catalogue"]
    repo = policy["owner"] + "/" + c["repo"]
    meta = repo_meta(api, repo, c["id"])
    core.need(not meta["fork"] and not meta["archived"], "Blog locale source ineligible")
    root = "/repos/" + repo
    branch = meta.get("default_branch")
    core.need(isinstance(branch, str) and branch, "Blog default branch unavailable")
    commit = gh.get_object(api, root + "/commits/" + quote(branch, safe=""))
    sha = commit.get("sha")
    core.need(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha),
            "Blog locale source revision unavailable")
    entries = api.get(root + "/contents/" + c["directory"], ref=sha)
    core.need(isinstance(entries, list) and len(entries) < c["max_entries"],
            "Blog locale listing unavailable or capped")
    locales = {}
    for entry in entries:
        core.need(isinstance(entry, dict), "invalid Blog listing entry")
        if entry.get("type") != "dir":
            continue
        name = entry.get("name")
        core.need(isinstance(name, str) and name not in {".", ".."} and "/" not in name,
                "invalid Blog article directory")
        obj = gh.get_object(api, root + "/contents/" + c["directory"] + "/" +
                            quote(name, safe="") + "/" + c["manifest"], ref=sha)
        core.need(obj.get("encoding") == "base64" and isinstance(obj.get("content"), str),
                "Blog manifest unavailable")
        try:
            raw = base64.b64decode("".join(obj["content"].split()), validate=True)
        except (ValueError, UnicodeError):
            raise core.CollectionError("invalid Blog manifest encoding") from None
        manifest = core.decode_json(raw, "Blog manifest")
        core.need(isinstance(manifest, dict), "invalid Blog manifest object")
        variants = manifest.get("variants")
        core.need(isinstance(variants, list) and variants, "missing Blog locale variants")
        for variant in variants:
            core.need(isinstance(variant, dict), "invalid Blog locale variant")
            slug, locale = variant.get("slug"), variant.get("locale")
            core.need(isinstance(slug, str) and core.SLUG.fullmatch(slug) and
                    slug not in {".", ".."} and isinstance(locale, str) and locale,
                    "invalid Blog locale variant")
            core.need(slug not in locales, "duplicate Blog locale slug")
            locales[slug] = locale
    core.need(locales, "empty Blog locale catalogue")
    final = repo_meta(api, repo, c["id"])
    if final["fork"] or final["archived"]:
        raise core.VisibilityError("Blog locale source eligibility changed")
    return locales
