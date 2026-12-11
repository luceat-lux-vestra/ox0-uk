"""Public Blog locale catalogue; not an article publication authority."""
import base64
import json
import re
from urllib.parse import quote

import focus_curation as fc


def collect_locales(api, policy, source, repo_meta):
    c = source["locale_catalogue"]
    repo = policy["owner"] + "/" + c["repo"]
    meta = repo_meta(api, repo, c["id"])
    fc.need(not meta["fork"] and not meta["archived"], "Blog locale source ineligible")
    root = "/repos/" + repo
    branch = meta.get("default_branch")
    fc.need(isinstance(branch, str) and branch, "Blog default branch unavailable")
    commit = api.get(root + "/commits/" + quote(branch, safe=""))
    fc.need(isinstance(commit, dict), "invalid Blog commit response")
    sha = commit.get("sha")
    fc.need(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha),
            "Blog locale source revision unavailable")
    entries = api.get(root + "/contents/" + c["directory"], ref=sha)
    fc.need(isinstance(entries, list) and len(entries) < c["max_entries"],
            "Blog locale listing unavailable or capped")
    locales = {}
    for entry in entries:
        fc.need(isinstance(entry, dict), "invalid Blog listing entry")
        if entry.get("type") != "dir":
            continue
        name = entry.get("name")
        fc.need(isinstance(name, str) and name not in {".", ".."} and "/" not in name,
                "invalid Blog article directory")
        obj = api.get(root + "/contents/" + c["directory"] + "/" +
                      quote(name, safe="") + "/" + c["manifest"], ref=sha)
        fc.need(isinstance(obj, dict) and obj.get("encoding") == "base64" and
                isinstance(obj.get("content"), str),
                "Blog manifest unavailable")
        try:
            manifest = json.loads(base64.b64decode("".join(obj["content"].split()), validate=True))
        except (ValueError, UnicodeError):
            raise fc.CollectionError("invalid Blog manifest encoding or JSON") from None
        fc.need(isinstance(manifest, dict), "invalid Blog manifest object")
        variants = manifest.get("variants")
        fc.need(isinstance(variants, list) and variants, "missing Blog locale variants")
        for variant in variants:
            fc.need(isinstance(variant, dict), "invalid Blog locale variant")
            slug, locale = variant.get("slug"), variant.get("locale")
            fc.need(isinstance(slug, str) and fc.SLUG.fullmatch(slug) and
                    slug not in {".", ".."} and isinstance(locale, str) and locale,
                    "invalid Blog locale variant")
            fc.need(slug not in locales, "duplicate Blog locale slug")
            locales[slug] = locale
    fc.need(locales, "empty Blog locale catalogue")
    final = repo_meta(api, repo, c["id"])
    if final["fork"] or final["archived"]:
        raise fc.VisibilityError("Blog locale source eligibility changed")
    return locales
