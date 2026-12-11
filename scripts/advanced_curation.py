"""Advanced public-only curation. Read-only; no publication or retained snapshot."""
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import argparse
import json
import os
import re
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, build_opener
import xml.etree.ElementTree as ET

import focus_curation as fc
import validate_site as vs
from blog_locale import collect_locales
from marketplace import collect_marketplace, update_url_allowed


REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", re.ASCII)
CLOSING = r"(?im)^ {0,3}(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)[ \t]+"
FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")
CONTAINER_PREFIX = re.compile(r"(?:[-+*]|[0-9]{1,9}[.)])(?=[ \t])|>")
INDENT = re.compile(r"[ \t]*")
INLINE_MARKER = re.compile(r"<!--|\x60+|<[A-Za-z/!?]")
BACKTICK_RUN = re.compile(r"\x60+")


def container_fence(line):
    """Consume each prefix and whitespace run once; no regex backtracking."""
    pos = 0
    while True:
        pos = INDENT.match(line, pos).end()
        if line.startswith(("`" * 3, "~~~"), pos):
            return True
        marker = CONTAINER_PREFIX.match(line, pos)
        if marker is None:
            return False
        pos = marker.end()


def closing_prose(body):
    # Recognize only unambiguous closing prose, not arbitrary GFM.
    # Track comments, fences and same-line code spans in source order.
    # Ambiguous multiline spans or raw markup suppress inferred evidence.
    fence, comment = None, False
    prose = []
    # GFM recognizes CRLF, CR and LF, not Python's broader splitlines set.
    for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        match = FENCE.match(line)
        if fence:
            if match and match[1][0] == fence[0] and len(match[1]) >= len(fence) and not match[2].strip(" \t"):
                fence = None
            continue
        if not comment and match:
            # A backtick fence info string cannot itself contain backticks.
            if match[1][0] == "`" and "`" in match[2]:
                return ""
            fence = match[1]
            continue
        # Without a GFM block parser we cannot prove the scope of a fence
        # opened in a list, block quote or deeply indented container. Abstain
        # from inferred closing evidence for that body rather than guess.
        if not comment and container_fence(line):
            return ""
        pos, parts = 0, []
        while pos < len(line):
            if comment:
                end = line.find("-->", pos)
                stop = len(line) if end < 0 else end + 3
                parts.append(" " * (stop - pos))
                pos = stop
                comment = end < 0
            else:
                marker = INLINE_MARKER.search(line, pos)
                if marker is None:
                    parts.append(line[pos:])
                    break
                begin, token = marker.start(), marker[0]
                parts.append(line[pos:begin])
                if token == "<!--":
                    if begin and line[begin - 1] == "\\":
                        return ""
                    pos = begin
                    comment = True
                elif token[0] == "<":
                    # Raw HTML can change block/inline interpretation across
                    # lines. Do not infer closing prose from ambiguous markup.
                    return ""
                else:
                    # An escaped opener can change delimiter pairing. Abstain
                    # rather than misread its later run as an inline closer.
                    if begin and line[begin - 1] == "\\":
                        return ""
                    close = next((run for run in BACKTICK_RUN.finditer(line, marker.end())
                                  if len(run[0]) == len(token)), None)
                    if close is None:
                        # The span may cross lines (or be unmatched). No
                        # complete GFM parser is available; fail closed.
                        return ""
                    # Keep a non-whitespace barrier: a leading code span
                    # must not turn a following keyword into a line start.
                    parts.append("\x00" * (close.end() - begin))
                    pos = close.end()
        prose.append("".join(parts))
    return "\n".join(prose)


def english_title(value, limit):
    if not isinstance(value, str):
        return None
    title = " ".join(value.split())
    if (not title or len(title) > limit or not vs.public_text_allowed(title) or
            not vs.public_characters_allowed(title)):
        return None
    if any(unicodedata.category(c) in {"Cc", "Cf"} or c in "<>" for c in title):
        return None
    letters = [c for c in title if c.isalpha()]
    if not letters or any("LATIN" not in unicodedata.name(c, "") for c in letters):
        return None
    return title


def editorial_text_allowed(value, limit):
    """Policy and projected editorial strings must already be normalized."""
    return isinstance(value, str) and english_title(value, limit) == value


def public_url(value, host, *, root=False):
    try:
        if not isinstance(value, str) or any(ord(c) <= 32 or ord(c) == 127 for c in value):
            return None
        u = urlsplit(value)
        path = unquote(u.path, errors="strict")
        valid = (u.scheme == "https" and u.netloc == host and
                 not u.query and not u.fragment and u.path.startswith("/") and
                 vs.public_text_allowed(value) and vs.public_text_allowed(path) and
                 (root or u.path != "/") and "%" not in path and
                 not any(c in path for c in "\\<>\r\n\t?#") and
                 not any(part in {".", ".."} for part in path.split("/")) and
                 not any(ord(c) < 32 or ord(c) == 127 for c in path))
        return value if valid else None
    except (ValueError, TypeError, UnicodeError, AttributeError):
        return None


def load():
    p = fc.policy_load()
    a = p["advanced"]
    for section, keys in (
        ("portfolio", ("slots", "min_score", "max_adoption_band")),
        ("publications", ("max_items", "max_feed_bytes", "max_page_bytes",
                          "max_items_per_feed", "max_title_chars", "max_sitemap_urls")),
        ("impact", ("report_slots", "outcome_slots", "recent_fix_days",
                    "min_body_chars", "min_score", "max_title_chars")),
    ):
        fc.need(all(fc.positive(a[section][key]) for key in keys),
                "invalid advanced policy")
    v = a["portfolio"]
    fc.need(set(v["weights"]) == {"documented", "stable_release", "adoption"} and
            all(fc.positive(x) for x in v["weights"].values()) and
            all(fc.positive(x) for x in v["star_thresholds"]) and
            sorted(set(v["star_thresholds"])) == v["star_thresholds"],
            "invalid portfolio policy")
    market = v["marketplace"]
    fc.need(market["host"] == "plugins.jetbrains.com" and fc.positive(market["max_bytes"]) and
            fc.positive(market["updates_page_size"]) and market["updates_page_size"] <= 20 and
            all(fc.positive(x) for x in market["download_thresholds"]) and
            sorted(set(market["download_thresholds"])) == market["download_thresholds"],
            "invalid Marketplace policy")
    sources = a["publications"]["sources"]
    fc.need(all(isinstance(x, dict) and
                editorial_text_allowed(x.get("name"), a["publications"]["max_title_chars"])
                for x in sources), "invalid publication display name")
    fc.need(len({x["name"] for x in sources}) == len(sources) and
            len({x["host"] for x in sources}) == len(sources), "duplicate feed source")
    for source in sources:
        host = source["host"]
        fc.need(host in {"ek.ox0.uk", "r2a.ox0.uk", "blog.ox0.uk"} and
                public_url("https://" + host + source["path"], host) and
                source["date_authority"] in {"page", "feed", "page_or_feed_order"} and
                source["allowed_languages"] == (["en"] if host == "blog.ox0.uk" else ["en", "ko"]),
                "invalid feed policy")
        fc.need(source["url_authority"] == ("canonical" if host == "blog.ox0.uk" else "canonical_or_og_sitemap") and
                (host == "blog.ox0.uk" or source.get("sitemap_path") == "/sitemap.xml"),
                "invalid public URL evidence policy")
        fc.need(("locale_catalogue" in source) == (host == "blog.ox0.uk"),
                "Writing requires public locale catalogue")
        if "locale_catalogue" in source:
            c = source["locale_catalogue"]
            fc.need(host == "blog.ox0.uk" and fc.positive(c["id"]) and
                    all(fc.SLUG.fullmatch(c[k]) and c[k] not in {".", ".."}
                        for k in ("repo", "directory", "manifest")) and
                    fc.positive(c["max_entries"]) and c["max_entries"] <= 1000,
                    "invalid public locale catalogue")
    for signal in a["impact"]["signals"].values():
        re.compile(signal["pattern"], re.I)
        fc.need(fc.positive(signal["points"]), "invalid evidence weight")
    for row in p["projects"]:
        fc.need(type(row["featured"]) is bool, "invalid featured eligibility")
        if "marketplace_xml_id" in row:
            fc.need(fc.SLUG.fullmatch(row["marketplace_xml_id"]) and row["marketplace_xml_id"] not in {".", ".."} and
                    fc.positive(row["marketplace_id"]),
                    "invalid Marketplace plugin identity")
        fc.need(not row["featured"] or row["role"] == "product", "invalid featured eligibility")
        if row["role"] == "product" and (row["focus"] or row["featured"]):
            limit = a["publications"]["max_title_chars"]
            fc.need(all(editorial_text_allowed(row.get(key), limit)
                        for key in ("display_name", "description")), "invalid project editorial text")
    return p


def repo_meta(api, repo, expected=None):
    fc.need(REPO.fullmatch(repo) and all(s not in {".", ".."} for s in repo.split("/")),
            "invalid repository slug")
    # The caller supplies only a site-scoped read-only/public-read credential.
    # Public eligibility is checked on the actual metadata before any detail reads.
    data = api.get("/repos/" + repo)
    if (not isinstance(data, dict) or not fc.positive(data.get("id")) or
            not isinstance(data.get("full_name"), str) or
            data["full_name"].casefold() != repo.casefold()):
        raise fc.VisibilityError("repository identity mismatch")
    if expected is not None and data["id"] != expected:
        raise fc.VisibilityError("repository ID changed")
    if data.get("private") is not False or data.get("visibility") != "public":
        raise fc.VisibilityError("repository no longer confirmed public")
    fc.need(type(data.get("fork")) is bool and type(data.get("archived")) is bool,
            "missing public repository metadata")
    return data


def featured_rank(p, candidates, focus=()):
    """Adoption is capped; unknown metrics are omitted, not imputed as zero."""
    cfg = p["advanced"]["portfolio"]
    w = cfg["weights"]
    ranked = []
    for row in candidates:
        if not row["documented"]:
            continue
        reasons = ["reviewable documentation"]
        score = w["documented"]
        if row["stable_release"] or row.get("marketplace"):
            score += w["stable_release"]
            reasons.append("stable distribution")
        stars = row.get("stars")
        downloads = (row.get("marketplace") or {}).get("downloads")
        bands = []
        if type(stars) is int and stars >= 0:
            bands.append(sum(stars >= t for t in cfg["star_thresholds"]))
        if type(downloads) is int and downloads >= 0:
            bands.append(sum(downloads >= t for t in cfg["marketplace"]["download_thresholds"]))
        if bands:
            band = min(cfg["max_adoption_band"], max(bands))
            score += band * w["adoption"]
            if band:
                reasons.append("public adoption signal")
        else:
            reasons.append("adoption unverified")
        if score >= cfg["min_score"]:
            ranked.append({**row, "score": score, "reasons": reasons})
    # Focus overlap is a tie-breaker, not a reason to select weak candidates.
    return sorted(ranked, key=lambda row: (-row["score"], row["id"] in focus,
                                           row["id"]))[:cfg["slots"]]


def collect_featured(api, p, now, focus=(), marketplace_client=None):
    candidates = []
    marketplace_client = marketplace_client or FeedClient(p)
    for row in p["projects"]:
        if not row["featured"]:
            continue
        repo = p["owner"] + "/" + row["name"]
        meta = repo_meta(api, repo, row["id"])
        if meta["fork"] or meta["archived"]:
            continue
        # Editorial descriptions come from reviewed catalogue, not arbitrary repo text.
        # README presence is an explicit documentation signal, not a quality assessment.
        # GitHub readme 404 is not distinguishable from a transport/permission failure
        # in the shared transport; do not convert it into a zero-quality metric.
        readme = fc.get_object(api, "/repos/" + repo + "/readme")
        fc.need(isinstance(readme, dict) and fc.positive(readme.get("size")),
                "documentation evidence unavailable")
        releases = api.pages("/repos/" + repo + "/releases")
        ids = set()
        stable = []
        for release in releases:
            rid = release.get("id")
            fc.need(fc.positive(rid) and rid not in ids, "duplicate release identity")
            ids.add(rid)
            if release.get("draft") is False and release.get("prerelease") is False:
                at = fc.utc(release.get("published_at"))
                if at <= now:
                    stable.append(at)
        marketplace = collect_marketplace(marketplace_client, p, row["marketplace_xml_id"], row["marketplace_id"], now) if row.get("marketplace_xml_id") else None
        final = repo_meta(api, repo, row["id"])
        if final["fork"] != meta["fork"] or final["archived"] != meta["archived"]:
            raise fc.VisibilityError("portfolio eligibility changed")
        candidates.append({"id": row["id"], "name": row["display_name"],
                           "description": row["description"], "url": "https://github.com/" + repo,
                           "documented": True, "stable_release": bool(stable), "marketplace": marketplace,
                           "stars": final.get("stargazers_count"),
                           "latest_release": max(stable).isoformat() if stable else None})
    selected = featured_rank(p, candidates, focus)
    for row in selected:
        meta = repo_meta(api, row["url"].removeprefix("https://github.com/"), row["id"])
        if meta["fork"] or meta["archived"]:
            raise fc.VisibilityError("selected portfolio eligibility changed")
    return selected


class PageMeta(HTMLParser):
    # Treat scripting-enabled noscript and other text-only elements as
    # opaque, including fake nested tags in their literal text.
    CDATA_CONTENT_ELEMENTS = HTMLParser.CDATA_CONTENT_ELEMENTS + (
        "noscript", "title", "textarea", "xmp", "iframe", "noembed", "noframes")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.langs, self.canonicals, self.published, self.og_urls = [], [], [], []
        self.ambiguous = False
        self.template_depth = 0
        self.plaintext = False

    def handle_endtag(self, tag):
        if tag == "template" and self.template_depth:
            self.template_depth -= 1

    def handle_startendtag(self, tag, attrs):
        # HTML non-void elements are not closed by a trailing slash.
        self.handle_starttag(tag, attrs)
        if tag in self.CDATA_CONTENT_ELEMENTS:
            self.set_cdata_mode(tag)

    def handle_starttag(self, tag, attrs):
        if tag == "plaintext":
            self.plaintext = True
        if self.plaintext:
            return
        if tag == "template":
            self.template_depth += 1
        if self.template_depth:
            return
        relevant = {"html": {"lang"}, "link": {"rel", "href"},
                    "meta": {"property", "itemprop", "content"}, "time": {"itemprop", "datetime"}}
        names = [key for key, _ in attrs if key in relevant.get(tag, set())]
        if len(names) != len(set(names)):
            self.ambiguous = True
            return
        data = dict(attrs)
        if tag == "html":
            self.langs.append(data.get("lang") or "")
        if tag == "link" and "canonical" in (data.get("rel") or "").lower().split():
            self.canonicals.append(data.get("href"))
        if tag == "meta" and data.get("property") == "og:url":
            self.og_urls.append(data.get("content"))
        if tag == "meta" and (data.get("property") or data.get("itemprop")) in {
                "article:published_time", "datePublished"}:
            self.published.append(data.get("content"))
        if tag == "time" and data.get("itemprop") == "datePublished":
            self.published.append(data.get("datetime"))


class FeedClient:
    def __init__(self, p):
        self.timeout = p["collection"]["timeout_seconds"]
        self.marketplace = p["advanced"]["portfolio"]["marketplace"]
        self.opener = build_opener(fc.NoRedirect())

    def get(self, url, host, limit, accept):
        fc.need(public_url(url, host) or (host == self.marketplace["host"] and
                update_url_allowed(url, self.marketplace)), "invalid publication source URL")
        try:
            with self.opener.open(Request(url, headers={"User-Agent": "ox0-public-curation",
                                                        "Accept": accept}),
                                  timeout=self.timeout) as response:
                fc.need(response.geturl() == url, "publication redirect rejected")
                data = fc.read_bounded(response, limit)
                return data
        except HTTPError as exc:
            code = exc.code
            exc.close()
            raise fc.CollectionError("public source HTTP " + str(code) + ": " + host + urlsplit(url).path) from None
        except (URLError, OSError, TimeoutError, HTTPException):
            raise fc.CollectionError("public source transport unavailable: " + host + urlsplit(url).path) from None


def decode_public_text(data, encoding):
    try:
        return data.decode(encoding)
    except UnicodeError:
        raise fc.CollectionError("invalid public source encoding") from None


def parse_feed(data, source, cfg, now):
    fc.need(len(data) <= cfg["max_feed_bytes"] and b"\x00" not in data,
            "invalid feed encoding or size")
    # Accept UTF-8 only; reject DTD/entity declarations before XML parsing.
    text = decode_public_text(data, "utf-8-sig")
    fc.need(not re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.I),
            "unsafe XML declaration")
    root = ET.fromstring(text)
    channel = root.find("channel")
    fc.need(root.tag == "rss" and channel is not None, "unexpected RSS structure")
    items = channel.findall("item")
    fc.need(len(items) <= cfg["max_items_per_feed"], "feed item cap")
    result, seen = [], set()
    for item in items:
        title = english_title(item.findtext("title"), cfg["max_title_chars"])
        link = public_url((item.findtext("link") or "").strip(), source["host"])
        if not title or not link:
            continue
        try:
            date = parsedate_to_datetime(item.findtext("pubDate") or "")
            fc.need(date.tzinfo is not None, "timezone required in RSS item date")
        except (ValueError, TypeError, fc.CollectionError):
            continue
        if date > now:
            continue
        fc.need(link not in seen, "duplicate feed item URL")
        seen.add(link)
        result.append({"source": source["name"], "title": title, "url": link,
                       "feed_date": date.astimezone(timezone.utc).isoformat()})
    return result


def parse_sitemap(data, host, cfg):
    fc.need(len(data) <= cfg["max_feed_bytes"] and b"\x00" not in data, "invalid sitemap encoding or size")
    text = decode_public_text(data, "utf-8-sig")
    fc.need(not re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.I), "unsafe sitemap XML")
    root = ET.fromstring(text)
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    fc.need(root.tag == ns + "urlset", "unexpected sitemap structure")
    items = list(root.findall(ns + "url"))
    fc.need(len(items) <= cfg["max_sitemap_urls"], "sitemap URL cap")
    urls = set()
    for item in items:
        locs = item.findall(ns + "loc")
        fc.need(len(locs) == 1 and locs[0].text is not None, "invalid sitemap entry")
        url = public_url(locs[0].text.strip(), host, root=True)
        fc.need(url and url not in urls, "invalid or duplicate sitemap URL")
        urls.add(url)
    return urls


def verify_publication(client, row, source, cfg, now, sitemap=None):
    meta = PageMeta()
    meta.feed(decode_public_text(client.get(row["url"], source["host"],
                                            cfg["max_page_bytes"], "text/html"), "utf-8"))
    meta.close()
    if meta.ambiguous:
        return None, "ambiguous_page_metadata"
    if len(meta.langs) != 1 or not re.fullmatch(r"[A-Za-z]{2}(?:-[A-Za-z0-9]+)*", meta.langs[0]):
        return None, "page_language_not_confirmed"
    lang = meta.langs[0].split("-")[0].lower()
    if lang not in source["allowed_languages"]:
        return None, "page_language_not_allowed"
    host, url = source["host"], row["url"]
    # A contradictory explicit canonical is never overridden by fallback evidence.
    if meta.canonicals:
        if len(meta.canonicals) != 1 or public_url(meta.canonicals[0], host) != url:
            return None, "canonical_not_confirmed"
        url_evidence = "canonical"
    elif (source["url_authority"] == "canonical_or_og_sitemap" and
          len(meta.og_urls) == 1 and public_url(meta.og_urls[0], host) == url and
          sitemap is not None and url in sitemap):
        url_evidence = "og_url_and_public_sitemap"
    else:
        return None, "canonical_not_confirmed"
    dates = {fc.utc(value) for value in meta.published if value}
    if len(dates) > 1:
        return None, "conflicting_publication_date"
    if dates:
        published = dates.pop()
        date_source = "page_publication_metadata"
    elif source["date_authority"] == "feed":
        published = fc.utc(row["feed_date"])
        date_source = "publisher_rss_pubdate"
    elif source["date_authority"] == "page_or_feed_order":
        published = None
        date_source = "feed_order_only"
    else:
        return None, "publication_date_not_confirmed"
    sort_at = published or fc.utc(row["feed_date"])
    if sort_at > now:
        return None, "future_publication"
    return {**row, "published": published.isoformat() if published else None,
            "sort_at": sort_at.isoformat(), "date_source": date_source, "url_evidence": url_evidence,
            "language": meta.langs[0], "language_label": "Article in Korean" if lang == "ko" else None}, None


def latest_rank(rows, limit):
    selected, sources, urls = [], set(), set()
    for row in sorted(rows, key=lambda x: (-fc.utc(x.get("sort_at") or x["published"]).timestamp(),
                                          x["source"], x["url"])):
        if row["source"] in sources or row["url"] in urls:
            continue
        selected.append(row)
        sources.add(row["source"])
        urls.add(row["url"])
        if len(selected) == limit:
            break
    return selected


def collect_latest(client, p, now, api=None):
    cfg = p["advanced"]["publications"]
    verified, coverage = [], {}
    for source in cfg["sources"]:
        host = source["host"]
        data = client.get("https://" + host + source["path"], host,
                          cfg["max_feed_bytes"], "application/rss+xml, application/xml")
        candidates = parse_feed(data, source, cfg, now)
        sitemap = (parse_sitemap(client.get("https://" + host + source["sitemap_path"], host,
                                            cfg["max_feed_bytes"], "application/xml"), host, cfg)
                   if source["url_authority"] == "canonical_or_og_sitemap" else None)
        fc.need(("locale_catalogue" in source) == (host == "blog.ox0.uk"),
                "Writing requires public locale catalogue")
        locales = collect_locales(api, p, source, repo_meta) if "locale_catalogue" in source else None
        reasons, admitted = {}, 0
        for row in candidates:
            if locales is not None:
                slug = unquote(urlsplit(row["url"]).path.rstrip("/").rsplit("/", 1)[-1])
                if locales.get(slug) != "en":
                    reasons["english_manifest_not_confirmed"] = reasons.get("english_manifest_not_confirmed", 0) + 1
                    continue
            result, reason = verify_publication(client, row, source, cfg, now, sitemap) if sitemap is not None else verify_publication(client, row, source, cfg, now)
            if result:
                verified.append(result)
                admitted += 1
            else:
                reasons[reason] = reasons.get(reason, 0) + 1
        coverage[source["name"]] = {"feed_candidates": len(candidates), "verified": admitted,
                                    "rejections": reasons}
    return latest_rank(verified, cfg["max_items"]), coverage


def evidence_score(body, cfg):
    if not isinstance(body, str) or len(body) < cfg["min_body_chars"]:
        return 0, []
    reasons = sorted(name for name, rule in cfg["signals"].items()
                     if re.search(rule["pattern"], body, re.I))
    return sum(cfg["signals"][name]["points"] for name in reasons), reasons


def recent_outcome(at, now, cfg):
    return now - timedelta(days=cfg["recent_fix_days"]) <= at <= now


def verified_fix(api, repo, issue, now, cfg):
    if issue.get("state") != "closed" or issue.get("state_reason") != "completed":
        return None
    closed = fc.utc(issue.get("closed_at"))
    if not recent_outcome(closed, now, cfg):
        return None
    number = issue["number"]
    target = (r"(?:" + re.escape(repo) + r")?#" + str(number) +
              r"|https://github\.com/" + re.escape(repo) + "/issues/" + str(number))
    # Match the entire reference token; permit ordinary terminal punctuation
    # only when followed by whitespace or end of input, not a URL suffix.
    closing = re.compile(CLOSING + "(?:" + target + r")(?=[.,;:!?]?(?:[ \t\n]|$))", re.I | re.M)
    root = "/repos/" + repo
    fixes = {}
    for event in api.pages(root + "/issues/" + str(number) + "/timeline"):
        if event.get("event") != "cross-referenced":
            continue
        source = (event.get("source") or {}).get("issue") or {}
        if (source.get("repository_url") or "").casefold() != (fc.API + root).casefold():
            continue
        pr_num = source.get("number")
        if not fc.positive(pr_num) or not source.get("pull_request") or pr_num in fixes:
            continue
        pr = fc.get_object(api, root + "/pulls/" + str(pr_num))
        fc.need(pr.get("number") == pr_num and
                (pr.get("base", {}).get("repo", {}).get("full_name") or "").casefold() ==
                repo.casefold(), "upstream PR identity mismatch")
        if pr.get("merged") is not True or not pr.get("merged_at"):
            continue
        merged = fc.utc(pr["merged_at"])
        # Closing keyword in real PR prose; code examples do not prove resolution.
        body = closing_prose(pr.get("body") or "")
        if recent_outcome(merged, now, cfg) and fc.utc(issue.get("created_at")) <= merged <= closed and closing.search(body):
            fixes[pr_num] = {"fix_url": "https://github.com/" + repo + "/pull/" + str(pr_num),
                             "merged": merged.isoformat()}
    return max(fixes.values(), key=lambda x: (x["merged"], x["fix_url"]), default=None)


def impact_rank(rows, cfg):
    outcomes = sorted((row for row in rows if row.get("fix") or row["kind"] == "merged_pr"),
                      key=lambda x: (-fc.utc(x["outcome_at"]).timestamp(), -x["score"], x["url"]))
    selected, repos, urls = [], set(), set()
    for row in outcomes:
        if row["repo"].casefold() in repos:
            continue
        selected.append(row)
        repos.add(row["repo"].casefold())
        urls.add(row["url"])
        if len(selected) == cfg["outcome_slots"]:
            break
    reports = sorted((row for row in rows if row["score"] >= cfg["min_score"] and
                      row["kind"] == "report" and not row.get("fix")),
                     key=lambda x: (-x["score"], -fc.utc(x["created"]).timestamp(), x["url"]))
    count = 0
    for row in reports:
        if row["url"] in urls or row["repo"].casefold() in repos:
            continue
        selected.append(row)
        repos.add(row["repo"].casefold())
        urls.add(row["url"])
        count += 1
        if count == cfg["report_slots"]:
            break
    return selected


def collect_impact(api, p, now):
    cfg, owner = p["advanced"]["impact"], p["owner"]
    states, candidates, seen = {}, [], set()
    for kind in ("issue", "pr"):
        query = "author:" + owner + " is:" + kind + " is:public -user:" + owner
        for item in fc.search_history(api, query, now, p):
            repo_url = item.get("repository_url") or ""
            fc.need(repo_url.startswith(fc.API + "/repos/"), "invalid external source host")
            repo = repo_url.removeprefix(fc.API + "/repos/")
            fc.need(REPO.fullmatch(repo) and all(s not in {".", ".."} for s in repo.split("/")),
                    "invalid external repository source")
            if repo.split("/")[0].casefold() == owner.casefold():
                continue
            number = item.get("number")
            fc.need(fc.positive(number), "invalid external issue number")
            key = repo.casefold(), number
            fc.need(key not in seen, "duplicate external thread")
            seen.add(key)
            if (item.get("user") or {}).get("login") != owner:
                raise fc.CollectionError("external author mismatch")
            score, reasons = evidence_score(item.get("body"), cfg)
            closed = item.get("closed_at")
            recent_closed = (item.get("state") == "closed" and closed and
                             recent_outcome(fc.utc(closed), now, cfg))
            if score < cfg["min_score"] and not recent_closed:
                continue
            if repo not in states:
                states[repo] = repo_meta(api, repo)
            meta = states[repo]
            if meta["fork"] or meta["archived"]:
                continue
            route = "pulls" if kind == "pr" else "issues"
            raw = fc.get_object(api, "/repos/" + repo + "/" + route + "/" + str(number))
            fc.need(raw.get("number") == number and (raw.get("user") or {}).get("login") == owner and
                    (raw.get("html_url") or "").casefold() ==
                    ("https://github.com/" + repo + ("/pull/" if kind == "pr" else "/issues/") +
                     str(number)).casefold(), "external contribution identity mismatch")
            title = english_title(raw.get("title"), cfg["max_title_chars"])
            if not title:
                continue
            created = fc.utc(raw.get("created_at"))
            if created > now:
                continue
            score, reasons = evidence_score(raw.get("body"), cfg)
            row = {"repo": repo, "number": number, "title": title, "created": created.isoformat(),
                   "score": score, "reasons": reasons,
                   "url": "https://github.com/" + repo + ("/pull/" if kind == "pr" else "/issues/") +
                   str(number), "kind": "report"}
            if kind == "pr":
                if raw.get("merged") is not True or not raw.get("merged_at"):
                    continue
                merged = fc.utc(raw["merged_at"])
                if not recent_outcome(merged, now, cfg):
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
        final = repo_meta(api, repo, initial["id"])
        if final["fork"] != initial["fork"] or final["archived"] != initial["archived"]:
            raise fc.VisibilityError("upstream eligibility changed")
    return impact_rank(candidates, cfg), {"searched_threads": len(seen),
                                         "candidate_count": len(candidates)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--section", required=True, choices=("featured", "latest", "notable"))
    parser.add_argument("--focus", type=int, nargs="*", default=[])
    args = parser.parse_args()
    try:
        p = load()
        now = datetime.now(timezone.utc)
        api = fc.GitHub(p, os.getenv("GITHUB_TOKEN"))
        if args.section == "featured":
            rows, coverage = collect_featured(api, p, now, args.focus), {}
        elif args.section == "latest":
            rows, coverage = collect_latest(FeedClient(p), p, now, api)
        else:
            rows, coverage = collect_impact(api, p, now)
        print(json.dumps({"section": args.section, "as_of": now.isoformat(),
                          "items": rows, "coverage": coverage},
                         sort_keys=True, indent=2, allow_nan=False))
    except (fc.CollectionError, ET.ParseError, ValueError, TypeError, KeyError,
            AttributeError, OSError, re.error) as exc:
        raise SystemExit("Advanced curation failed: " + str(exc) if isinstance(exc, fc.CollectionError)
                         else "Advanced curation failed: invalid source or policy") from None


if __name__ == "__main__":
    main()
