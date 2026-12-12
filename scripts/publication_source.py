"""RSS, sitemap and document-metadata evidence for public publications."""
from datetime import timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import re
import time
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET

import curation_core as core
import curation_rank as ranking
from public_source import FeedClient, english_title, publication_language, public_url
from repository_source import repo_meta
from blog_locale import collect_locales, collect_locales_bounded
import github_source as gh


class PageMeta(HTMLParser):
    # Treat scripting-enabled noscript and other text-only elements as
    # opaque, including fake nested tags in their literal text.
    CDATA_CONTENT_ELEMENTS = HTMLParser.CDATA_CONTENT_ELEMENTS + (
        "noscript", "title", "textarea", "xmp", "iframe", "noembed", "noframes")

    # HTML foreign-content parsing can pop SVG/MathML on these tokens.
    # This tokenizer is not an HTML5 tree builder: reject the transition
    # rather than risk treating hidden HTML metadata as absent.
    FOREIGN_BREAKOUT = frozenset(
        "b big blockquote body br center code dd div dl dt em embed h1 h2 h3 h4 h5 h6 "
        "head hr i img li listing menu meta nobr ol p pre ruby s small span strong strike "
        "sub sup table tt u ul var".split())
    FOREIGN_INTEGRATION = frozenset(
        ("foreignobject", "desc", "title", "mi", "mo", "mn", "ms", "mtext", "annotation-xml"))

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.langs, self.canonicals, self.published, self.og_urls = [], [], [], []
        self.ambiguous = False
        self.template_depth = 0
        self.foreign_contexts = []
        self.foreign_integration = 0
        self.plaintext = False

    def handle_data(self, data):
        # HTMLParser does not consistently implement HTML5 script escaped/
        # double-escaped states. A script comment opener is unsupported.
        if self.cdata_elem == "script" and "<!--" in data:
            self.ambiguous = True

    def set_cdata_mode(self, tag, *args, **kwargs):
        # Foreign title/desc etc. are not HTML RCDATA. Do not hide tokens
        # that could switch namespace or supply conflicting metadata.
        if not self.foreign_contexts:
            super().set_cdata_mode(tag, *args, **kwargs)

    def handle_endtag(self, tag):
        if self.foreign_contexts:
            if tag in {"p", "br"}:
                self.ambiguous = True
            if tag == self.foreign_contexts[-1]:
                self.foreign_contexts.pop()
                if tag in self.FOREIGN_INTEGRATION:
                    self.foreign_integration -= 1
            elif tag in {"svg", "math"} or tag in self.FOREIGN_INTEGRATION:
                self.ambiguous = True
            return
        if tag == "template" and self.template_depth:
            self.template_depth -= 1

    def handle_startendtag(self, tag, attrs):
        # HTML non-void elements are not closed by a trailing slash.
        self.handle_starttag(tag, attrs)
        if self.foreign_contexts and self.foreign_contexts[-1] == tag:
            self.handle_endtag(tag)
        if tag in self.CDATA_CONTENT_ELEMENTS and not self.foreign_contexts:
            self.set_cdata_mode(tag)

    def handle_starttag(self, tag, attrs):
        # Ignore ordinary foreign content; fail closed on unsupported
        # namespace transitions or possible HTML metadata at integration
        # points. Track nested root/integration contexts, not ordinary
        # foreign elements; a mismatched context close is ambiguous.
        if tag in {"svg", "math"}:
            self.foreign_contexts.append(tag)
            return
        if self.foreign_contexts:
            if (tag in self.FOREIGN_BREAKOUT or
                    (tag == "font" and any(key in {"color", "face", "size"} for key, _ in attrs)) or
                    (self.foreign_integration and tag in {"html", "link", "meta", "time", "template",
                                                         "plaintext", "script", "style", "textarea",
                                                         "xmp", "iframe", "noembed", "noframes", "noscript"})):
                self.ambiguous = True
            if tag in self.FOREIGN_INTEGRATION:
                # Nested integration names may themselves be HTML tokens.
                # Reject that unsupported transition rather than guess.
                if self.foreign_integration:
                    self.ambiguous = True
                self.foreign_contexts.append(tag)
                self.foreign_integration += 1
            return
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
        if tag == "link" and "canonical" in re.split(r"[ \t\r\n\f]+", (data.get("rel") or "").lower()):
            self.canonicals.append(data.get("href"))
        if tag == "meta" and data.get("property") == "og:url":
            self.og_urls.append(data.get("content"))
        if tag == "meta" and (data.get("property") or data.get("itemprop")) in {
                "article:published_time", "datePublished"}:
            self.published.append(data.get("content"))
        if tag == "time" and data.get("itemprop") == "datePublished":
            self.published.append(data.get("datetime"))


def decode_public_text(data, encoding):
    try:
        return data.decode(encoding)
    except UnicodeError:
        raise core.CollectionError("invalid public source encoding") from None


class NoDTDTreeBuilder(ET.TreeBuilder):
    """Abort at the DOCTYPE callback before processing DTD/entity contents."""
    def doctype(self, name, pubid, system):
        raise core.CollectionError("unsafe XML declaration")


def parse_public_xml(data, limit):
    core.need(len(data) <= limit and b"\x00" not in data,
              "invalid public XML encoding or size")
    text = decode_public_text(data, "utf-8-sig")
    # Parser-level detection permits literal declaration-like text in comments,
    # CDATA and processing instructions but never processes an actual DTD.
    return ET.fromstring(text, parser=ET.XMLParser(target=NoDTDTreeBuilder()))


def parse_feed(data, source, cfg, now):
    root = parse_public_xml(data, cfg["max_feed_bytes"])
    channels = root.findall("channel")
    core.need(root.tag == "rss" and len(channels) == 1, "unexpected RSS structure")
    items = channels[0].findall("item")
    core.need(len(items) <= cfg["max_items_per_feed"], "feed item cap")
    result, seen = [], set()
    for item in items:
        title = english_title(item.findtext("title"), cfg["max_title_chars"])
        link = public_url((item.findtext("link") or "").strip(), source["host"])
        if not title or not link:
            continue
        try:
            date = parsedate_to_datetime(item.findtext("pubDate") or "")
            core.need(date.tzinfo is not None, "timezone required in RSS item date")
            feed_date = date.astimezone(timezone.utc).isoformat()
        except (ValueError, TypeError, OverflowError, core.CollectionError):
            feed_date = None
        core.need(link not in seen, "duplicate feed item URL")
        seen.add(link)
        result.append({"source": source["name"], "title": title, "url": link,
                       "feed_date": feed_date})
    return result


def parse_sitemap(data, host, cfg):
    root = parse_public_xml(data, cfg["max_feed_bytes"])
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    core.need(root.tag == ns + "urlset", "unexpected sitemap structure")
    items = list(root.findall(ns + "url"))
    core.need(len(items) <= cfg["max_sitemap_urls"], "sitemap URL cap")
    urls = set()
    for item in items:
        locs = item.findall(ns + "loc")
        core.need(len(locs) == 1 and locs[0].text is not None, "invalid sitemap entry")
        url = public_url(locs[0].text.strip(), host, root=True)
        core.need(url and url not in urls, "invalid or duplicate sitemap URL")
        urls.add(url)
    return urls


def date_authority_allowed(source):
    authority = source["date_authority"]
    return (authority in {"page", "page_or_feed_order"} or
            (source["host"] == "blog.ox0.uk" and authority == "feed"))


def verify_publication(client, row, source, cfg, now, sitemap=None):
    core.need(date_authority_allowed(source), "invalid publication date authority")
    meta = PageMeta()
    text = decode_public_text(client.get(row["url"], source["host"],
                                         cfg["max_page_bytes"], "text/html"), "utf-8")
    # Marked sections are context-dependent in HTML5 and not handled
    # consistently by HTMLParser across versions. Reject unsupported syntax
    # before tokenization, even in otherwise inert markup.
    # HTMLParser differs from HTML5 on abruptly closed comments. Reject
    # unsupported delimiters conservatively, even in inert text.
    if "<![" in text or re.search(r"<!--(?:>|->)|--!>|--[ \t\r\n\f]+>", text):
        return None, "ambiguous_page_metadata"
    meta.feed(text)
    meta.close()
    if meta.ambiguous or meta.foreign_contexts or meta.template_depth or meta.cdata_elem:
        return None, "ambiguous_page_metadata"
    if len(meta.langs) != 1 or not publication_language(meta.langs[0], ("en", "ko")):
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
          len(meta.og_urls) == 1 and public_url(meta.og_urls[0], host) == url):
        urls = sitemap() if callable(sitemap) else sitemap
        if urls is None or url not in urls:
            return None, "canonical_not_confirmed"
        url_evidence = "og_url_and_public_sitemap"
    else:
        return None, "canonical_not_confirmed"
    try:
        dates = {core.utc(value) for value in meta.published}
    except core.CollectionError:
        return None, "invalid_publication_date"
    if len(dates) > 1:
        return None, "conflicting_publication_date"
    if dates:
        published = dates.pop()
        date_source = "page_publication_metadata"
    elif source["date_authority"] == "feed" and row.get("feed_date") is not None:
        published = core.utc(row["feed_date"])
        date_source = "publisher_rss_pubdate"
    elif source["date_authority"] == "page_or_feed_order" and row.get("feed_date") is not None:
        published = None
        date_source = "feed_order_only"
    else:
        return None, "publication_date_not_confirmed"
    sort_at = published or core.utc(row["feed_date"])
    if sort_at > now:
        return None, "future_publication"
    return {**row, "published": published.isoformat() if published else None,
            "sort_at": sort_at.isoformat(), "date_source": date_source, "url_evidence": url_evidence,
            "language": meta.langs[0], "language_label": "Article in Korean" if lang == "ko" else None}, None




class OriginBudget:
    """One monotonic deadline, shared by all requests for a single origin."""
    def __init__(self, client, seconds):
        self.client = client
        self.deadline = time.monotonic() + seconds

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        core.need(remaining > 0, "publication origin deadline exceeded")
        return remaining

    def get(self, url, host, limit, accept):
        timeout = self.remaining()
        if isinstance(self.client, FeedClient):
            data = self.client.get(url, host, limit, accept, timeout=timeout)
        else:
            data = self.client.get(url, host, limit, accept)
        self.remaining()
        return data


def collect_publication_source(client, source, cfg, now, api, p):
    """Return evidence from one origin only after its entire collection completes."""
    client = OriginBudget(client, cfg["max_origin_seconds"])
    verified = []
    host = source["host"]
    data = client.get("https://" + host + source["path"], host,
                      cfg["max_feed_bytes"], "application/rss+xml, application/xml")
    candidates = parse_feed(data, source, cfg, now)
    sitemap = None

    def load_sitemap():
        nonlocal sitemap
        if sitemap is None:
            sitemap = parse_sitemap(client.get("https://" + host + source["sitemap_path"], host,
                                               cfg["max_feed_bytes"], "application/xml"), host, cfg)
        return sitemap

    sitemap_reader = load_sitemap if source["url_authority"] == "canonical_or_og_sitemap" else None
    core.need(("locale_catalogue" in source) == (host == "blog.ox0.uk"),
            "Writing requires public locale catalogue")
    locales = None
    if "locale_catalogue" in source:
        if isinstance(api, gh.GitHub):
            locales = collect_locales_bounded(api, p, source, client.remaining())
        else:
            locales = collect_locales(api, p, source, repo_meta)
        client.remaining()
    reasons, admitted = {}, 0
    for row in candidates:
        client.remaining()
        if locales is not None:
            slug = unquote(urlsplit(row["url"]).path.rstrip("/").rsplit("/", 1)[-1])
            if locales.get(slug) != "en":
                reasons["english_manifest_not_confirmed"] = reasons.get("english_manifest_not_confirmed", 0) + 1
                continue
        if sitemap_reader is not None:
            result, reason = verify_publication(client, row, source, cfg, now, sitemap_reader)
        else:
            result, reason = verify_publication(client, row, source, cfg, now)
        if result:
            verified.append(result)
            admitted += 1
        else:
            reasons[reason] = reasons.get(reason, 0) + 1
    client.remaining()
    return verified, {"status": "complete", "feed_candidates": len(candidates),
                      "verified": admitted, "rejections": reasons}


def collect_latest(client, p, now, api=None, isolate=False, validate=None):
    """Strict by default; production can isolate a failed publication origin."""
    cfg = p["advanced"]["publications"]
    verified, coverage, failures = [], {}, []
    for source in cfg["sources"]:
        name = source["name"]
        try:
            rows, report = collect_publication_source(client, source, cfg, now, api, p)
            # Validate the origin's potential card before it participates in
            # cross-origin selection. A later source failure cannot leak an
            # earlier, partially collected card from that same origin.
            if validate is not None:
                validate(ranking.latest_rank(rows, 1))
        except (core.CollectionError, ET.ParseError) + core.DATA_ERRORS as exc:
            if not isolate:
                raise
            failures.append(exc)
            coverage[name] = {"status": "unavailable", "error": type(exc).__name__}
            continue
        verified.extend(rows)
        coverage[name] = report
    if failures and len(failures) == len(cfg["sources"]):
        # Preserve visibility errors so the all-section retention gate cannot
        # reuse an unconfirmed public snapshot.
        raise next((exc for exc in failures if isinstance(exc, core.VisibilityError)),
                   core.CollectionError("no publication source completed"))
    return ranking.latest_rank(verified, cfg["max_items"]), coverage
