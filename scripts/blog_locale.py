"""Public Blog locale catalogue; not an article publication authority."""
import base64
import json
from pathlib import Path
import re
import subprocess
import sys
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

def collect_locales_bounded(api, policy, source, timeout):
    """Run the complete locale catalogue read within the origin's remaining budget."""
    # Keep the credential out of the command line and never include worker output
    # in failure diagnostics. The worker uses the same read-only catalogue code.
    payload = json.dumps({"policy": policy, "source": source,
                          "authorization": api.headers.get("Authorization")}).encode("utf-8")
    try:
        result = subprocess.run([sys.executable, str(Path(__file__).resolve())],
                                input=payload, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise core.CollectionError("Blog locale deadline exceeded") from None
    except OSError:
        raise core.CollectionError("Blog locale worker unavailable") from None
    if result.returncode == 3:
        raise core.VisibilityError("Blog locale source eligibility not confirmed")
    core.need(result.returncode == 0 and
              len(result.stdout) <= policy["collection"]["max_response_bytes"],
              "Blog locale worker failed")
    return core.decode_json(result.stdout, "Blog locale catalogue")


if __name__ == "__main__":
    from repository_source import repo_meta
    try:
        payload = core.decode_json(sys.stdin.buffer.read(), "Blog locale request")
        policy = payload["policy"]
        api = gh.GitHub(policy)
        if payload["authorization"]:
            api.headers["Authorization"] = payload["authorization"]
        locales = collect_locales(api, policy, payload["source"], repo_meta)
        data = json.dumps(locales, ensure_ascii=True).encode("utf-8")
        core.need(len(data) <= policy["collection"]["max_response_bytes"], "Blog locale output cap")
    except core.VisibilityError:
        raise SystemExit(3) from None
    except (core.CollectionError, OSError) + core.DATA_ERRORS:
        raise SystemExit(2) from None
    sys.stdout.buffer.write(data)
