"""Advanced public-only curation CLI and policy validation."""
from datetime import datetime, timezone
import argparse
import json
import os
import re
import xml.etree.ElementTree as ET

import curation_core as core
import github_source as gh
from public_source import editorial_text_allowed, public_url, FeedClient
from portfolio_source import collect_featured
from publication_source import collect_latest
from contribution_source import collect_impact


def load():
    p = core.policy_load()
    a = p["advanced"]
    for section, keys in (
        ("portfolio", ("slots", "min_score", "max_adoption_band")),
        ("publications", ("max_items", "max_feed_bytes", "max_page_bytes",
                          "max_items_per_feed", "max_title_chars", "max_sitemap_urls",
                          "max_origin_seconds")),
        ("impact", ("report_slots", "outcome_slots", "recent_fix_days",
                    "min_body_chars", "min_score", "max_title_chars")),
    ):
        core.need(all(core.positive(a[section][key]) for key in keys),
                "invalid advanced policy")
    v = a["portfolio"]
    core.need(set(v["weights"]) == {"documented", "stable_release", "adoption"} and
            all(core.positive(x) for x in v["weights"].values()) and
            all(core.positive(x) for x in v["star_thresholds"]) and
            sorted(set(v["star_thresholds"])) == v["star_thresholds"],
            "invalid portfolio policy")
    market = v["marketplace"]
    core.need(market["host"] == "plugins.jetbrains.com" and core.positive(market["max_bytes"]) and
            core.positive(market["updates_page_size"]) and market["updates_page_size"] <= 20 and
            all(core.positive(x) for x in market["download_thresholds"]) and
            sorted(set(market["download_thresholds"])) == market["download_thresholds"],
            "invalid Marketplace policy")
    sources = a["publications"]["sources"]
    core.need(all(isinstance(x, dict) and
                editorial_text_allowed(x.get("name"), a["publications"]["max_title_chars"])
                for x in sources), "invalid publication display name")
    core.need(len({x["name"] for x in sources}) == len(sources) and
            len({x["host"] for x in sources}) == len(sources), "duplicate feed source")
    for source in sources:
        host = source["host"]
        core.need(host in {"ek.ox0.uk", "r2a.ox0.uk", "blog.ox0.uk"} and
                public_url("https://" + host + source["path"], host) and
                source["date_authority"] in {"page", "feed", "page_or_feed_order"} and
                source["allowed_languages"] == (["en"] if host == "blog.ox0.uk" else ["en", "ko"]),
                "invalid feed policy")
        core.need(source["url_authority"] == ("canonical" if host == "blog.ox0.uk" else "canonical_or_og_sitemap") and
                (host == "blog.ox0.uk" or source.get("sitemap_path") == "/sitemap.xml"),
                "invalid public URL evidence policy")
        core.need(("locale_catalogue" in source) == (host == "blog.ox0.uk"),
                "Writing requires public locale catalogue")
        if "locale_catalogue" in source:
            c = source["locale_catalogue"]
            core.need(host == "blog.ox0.uk" and core.positive(c["id"]) and
                    all(core.SLUG.fullmatch(c[k]) and c[k] not in {".", ".."}
                        for k in ("repo", "directory", "manifest")) and
                    core.positive(c["max_entries"]) and c["max_entries"] <= 1000,
                    "invalid public locale catalogue")
    for signal in a["impact"]["signals"].values():
        re.compile(signal["pattern"], re.I)
        core.need(core.positive(signal["points"]), "invalid evidence weight")
    for row in p["projects"]:
        core.need(type(row["featured"]) is bool, "invalid featured eligibility")
        if "marketplace_xml_id" in row:
            core.need(core.SLUG.fullmatch(row["marketplace_xml_id"]) and row["marketplace_xml_id"] not in {".", ".."} and
                    core.positive(row["marketplace_id"]),
                    "invalid Marketplace plugin identity")
        core.need(not row["featured"] or row["role"] == "product", "invalid featured eligibility")
        if row["role"] == "product" and (row["focus"] or row["featured"]):
            limit = a["publications"]["max_title_chars"]
            core.need(all(editorial_text_allowed(row.get(key), limit)
                        for key in ("display_name", "description")), "invalid project editorial text")
    return p


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--section", required=True, choices=("featured", "latest", "notable"))
    parser.add_argument("--focus", type=int, nargs="*", default=[])
    args = parser.parse_args()
    try:
        p = load()
        now = datetime.now(timezone.utc)
        api = gh.GitHub(p, os.getenv("GITHUB_TOKEN"))
        if args.section == "featured":
            rows, coverage = collect_featured(api, p, now, args.focus), {}
        elif args.section == "latest":
            rows, coverage = collect_latest(FeedClient(p), p, now, api)
        else:
            rows, coverage = collect_impact(api, p, now)
        print(json.dumps({"section": args.section, "as_of": now.isoformat(),
                          "items": rows, "coverage": coverage},
                         sort_keys=True, indent=2, allow_nan=False))
    except (core.CollectionError, ET.ParseError, ValueError, TypeError, KeyError,
            AttributeError, OSError, re.error) as exc:
        raise SystemExit("Advanced curation failed: " + str(exc) if isinstance(exc, core.CollectionError)
                         else "Advanced curation failed: invalid source or policy") from None


if __name__ == "__main__":
    main()
