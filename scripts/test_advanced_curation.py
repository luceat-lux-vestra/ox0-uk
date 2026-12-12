"""Offline independent tests for advanced public curation."""
from datetime import datetime, timezone
import unittest

from curation_test_fixtures import publication_sources
import advanced_curation as ac
import contribution_source as contributions
import publication_source as publications
import public_source as publics
import curation_core as core
import curation_rank as ranking


NOW = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
PAST = "2026-12-09T10:00:00Z"


class Client:
    def __init__(self, html):
        self.html = html

    def get(self, url, host, limit, accept):
        if not publics.public_url(url, host):
            raise AssertionError("unsafe URL requested")
        return self.html.encode("utf-8")


class PublicationTest(unittest.TestCase):
    def setUp(self):
        self.p = ac.load()
        self.cfg = self.p["advanced"]["publications"]
        self.cfg.update(max_feed_bytes=4096, max_page_bytes=4096,
                        max_items_per_feed=10, max_sitemap_urls=10,
                        max_title_chars=240, max_origin_seconds=120,
                        sources=publication_sources())
        self.source = next(row for row in self.cfg["sources"] if row["host"] == "ek.ox0.uk")
        self.blog = next(row for row in self.cfg["sources"] if row["host"] == "blog.ox0.uk")
        self.url = "https://ek.ox0.uk/concepts/test"
        self.row = {"source": self.source["name"], "title": "Concurrency", "url": self.url,
                    "feed_date": PAST}

    def html(self, lang="en", canonical=None, date=PAST):
        return ('<html lang="' + lang + '"><head><link rel="canonical" href="' +
                (canonical or self.url) + '">' +
                ('<meta property="article:published_time" content="' + date + '">' if date else "") +
                '</head></html>')

    def test_url_boundary(self):
        for url in (
            "http://ek.ox0.uk/x", "https://ek.ox0.uk.evil.example/x",
            "https://ek.ox0.uk@evil.example/x", "https://ek.ox0.uk:443/x",
            "https://ek.ox0.uk/%2e%2e/secret", "https://ek.ox0.uk/%252e%252e/secret",
            "https://ek.ox0.uk/x%5cy", "https://ek.ox0.uk/x?redirect=elsewhere",
            "https://ek.ox0.uk/x#frag", "https://ek.ox0.uk/%0a",
            "https://ek.ox0.uk/x?", "https://ek.ox0.uk/x#",
        ):
            with self.subTest(url=url):
                self.assertIsNone(publics.public_url(url, "ek.ox0.uk"))
        self.assertEqual(publics.public_url(self.url, "ek.ox0.uk"), self.url)

    def test_title_policy(self):
        for text in ("한글 제목", "English 한글", "<script>hello</script>",
                     "stats.ox0.uk", "no\u202eevil"):
            self.assertIsNone(publics.english_title(text, 100))
        self.assertEqual(publics.english_title("  Rust — reliability  ", 100), "Rust — reliability")

    def test_rss_plain_projection(self):
        self.cfg["max_items_per_feed"] = 3
        xml = b"""<rss version="2.0"><channel>
            <item><title>Concurrency</title><link>https://ek.ox0.uk/concepts/test</link>
            <pubDate>Wed, 09 Dec 2026 10:00:00 GMT</pubDate>
            <description>RAW BODY</description></item>
            <item><title>Foreign source</title><link>https://evil.example/a</link>
            <pubDate>Wed, 09 Dec 2026 10:00:00 GMT</pubDate></item>
            <item><title>Undated</title><link>https://ek.ox0.uk/undated</link></item>
            </channel></rss>"""
        rows = publications.parse_feed(xml, self.source, self.cfg, NOW)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["title"], "Concurrency")
        self.assertIsNone(rows[1]["feed_date"])
        self.assertNotIn("RAW BODY", str(rows))

    def test_future_feed_date_uses_verified_page_authority(self):
        xml = (f"<rss><channel><item><title>Concurrency</title><link>{self.url}</link>"
               "<pubDate>Fri, 11 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>").encode()
        self.cfg["max_items_per_feed"] = 1
        row, = publications.parse_feed(xml, self.source, self.cfg, NOW)
        result, reason = publications.verify_publication(Client(self.html()), row, self.source, self.cfg, NOW)
        self.assertIsNone(reason)
        self.assertEqual(result["published"], "2026-12-09T10:00:00+00:00")
        result, reason = publications.verify_publication(Client(self.html(date=None)), row, self.source, self.cfg, NOW)
        self.assertIsNone(result)
        self.assertEqual(reason, "future_publication")

    def test_missing_feed_date_requires_page_evidence(self):
        row = dict(self.row, feed_date=None)
        result, reason = publications.verify_publication(Client(self.html()), row, self.source, self.cfg, NOW)
        self.assertIsNone(reason)
        self.assertEqual(result["published"], "2026-12-09T10:00:00+00:00")
        result, reason = publications.verify_publication(Client(self.html(date=None)), row, self.source, self.cfg, NOW)
        self.assertIsNone(result)
        self.assertEqual(reason, "publication_date_not_confirmed")

    def test_language_and_unclosed_foreign_metadata_rejected(self):
        for tag in ("en-" + "a-" * 40 + "US", "en-abcdefghi"):
            result, reason = publications.verify_publication(Client(self.html(lang=tag)), self.row, self.source, self.cfg, NOW)
            self.assertIsNone(result)
            self.assertEqual(reason, "page_language_not_confirmed")
        html = ('<html lang="en"><meta property="og:url" content="' + self.url +
                '"><svg><title>unclosed<link rel="canonical" href="https://ek.ox0.uk/other">')
        result, reason = publications.verify_publication(Client(html), self.row, self.source, self.cfg, NOW, {self.url})
        self.assertIsNone(result)
        self.assertEqual(reason, "ambiguous_page_metadata")

    def test_foreign_breakout_never_establishes_canonical_absence(self):
        prefix = '<html lang="en"><meta property="og:url" content="' + self.url + '">'
        link = '<link rel="canonical" href="https://ek.ox0.uk/other">'
        for foreign in (
            "<svg><p></p>" + link + "</svg>",
            "<math><div></div>" + link + "</math>",
            '<svg><font color="red">' + link + "</font></svg>",
            "<svg></p>" + link + "</svg>",
            "<svg></br>" + link + "</svg>",
            "<svg><title>" + link + "</title></svg>",
            "<svg><foreignObject>" + link + "</foreignObject></svg>",
            "<math><mtext>" + link + "</mtext></math>",
            '<math><annotation-xml encoding="text/html">' + link + "</annotation-xml></math>",
            "<svg><math></svg></math></svg>",
        ):
            with self.subTest(foreign=foreign):
                def sitemap():
                    self.fail("ambiguous metadata must not request sitemap")
                result, reason = publications.verify_publication(
                    Client(prefix + foreign), self.row, self.source, self.cfg, NOW, sitemap)
                self.assertIsNone(result)
                self.assertEqual(reason, "ambiguous_page_metadata")
        # Ordinary foreign markup and a fully parsed page with no HTML
        # canonical still permit matching OG/sitemap evidence.
        for foreign in ("", "<svg>" + link + "</svg>",
                        "<svg><title>Diagram</title><path d='M0 0'/></svg>",
                        "<math><mi>x</mi></math>"):
            with self.subTest(control=foreign):
                result, reason = publications.verify_publication(
                    Client(prefix + foreign), self.row, self.source, self.cfg, NOW, {self.url})
                self.assertIsNone(reason)
                self.assertEqual(result["url_evidence"], "og_url_and_public_sitemap")

    def test_foreign_integration_scope_ends_at_matching_close(self):
        prefix = self.html().replace("</head></html>", "</head>")
        for foreign in ("<svg><title>Diagram</title><style>path { fill: red; }</style></svg>",
                        "<svg><title/><style>path { fill: red; }</style></svg>",
                        "<math><mi>x</mi><mrow><mn>1</mn><mo>+</mo><mn>2</mn></mrow></math>"):
            with self.subTest(control=foreign):
                result, reason = publications.verify_publication(
                    Client(prefix + foreign + "</html>"), self.row, self.source, self.cfg, NOW)
                self.assertIsNone(reason)
                self.assertEqual(result["url_evidence"], "canonical")
        for foreign in ('<svg><title><link rel="canonical" href="https://ek.ox0.uk/other"></title></svg>',
                        "<svg><title></svg></title>", "<svg><title><math></title></math></svg>"):
            with self.subTest(ambiguous=foreign):
                result, reason = publications.verify_publication(
                    Client(prefix + foreign + "</html>"), self.row, self.source, self.cfg, NOW)
                self.assertIsNone(result)
                self.assertEqual(reason, "ambiguous_page_metadata")

    def test_unsupported_html_marked_sections_and_script_escape(self):
        prefix = '<html lang="en"><meta property="og:url" content="' + self.url + '">'
        matching = '<link rel="canonical" href="' + self.url + '">'
        conflicting = '<link rel="canonical" href="https://ek.ox0.uk/other">'
        for fragment in ("<![CDATA[example>" + conflicting + "]]>",
                         "<script><!--<script></script>" + matching + "</script>",
                         "<script><!--<script></script>" + conflicting + "</script>"):
            with self.subTest(fragment=fragment):
                result, reason = publications.verify_publication(
                    Client(prefix + fragment), self.row, self.source, self.cfg, NOW, {self.url})
                self.assertIsNone(result)
                self.assertEqual(reason, "ambiguous_page_metadata")
        for fragment, evidence in (("<script>const x = 1;</script>" + matching, "canonical"),
                                   ("<script>const x = 1;</script>", "og_url_and_public_sitemap"),
                                   ("<!-- ordinary comment -->" + matching, "canonical")):
            with self.subTest(control=fragment):
                result, reason = publications.verify_publication(
                    Client(prefix + fragment), self.row, self.source, self.cfg, NOW, {self.url})
                self.assertIsNone(reason)
                self.assertEqual(result["url_evidence"], evidence)

    def test_origin_budget_passes_remaining_timeout_and_rejects_late_result(self):
        from unittest.mock import patch
        client = publics.FeedClient(self.p)
        with patch.object(publications.time, "monotonic", side_effect=[0, 3, 11]), \
             patch.object(client, "get", return_value=b"{}") as get:
            budget = publications.OriginBudget(client, 10)
            with self.assertRaisesRegex(core.CollectionError, "origin deadline"):
                budget.get(self.url, self.source["host"], 10, "text/html")
            self.assertEqual(get.call_args.kwargs["timeout"], 7)

    def test_sitemap_requested_only_for_matching_og_fallback(self):
        source, cfg, url, html = self.source, self.cfg, self.url, self.html()
        cfg["max_items_per_feed"] = 2
        second = url + "-two"
        feed = ("<rss><channel>" + "".join(
            f"<item><title>Public article</title><link>{link}</link>"
            "<pubDate>Wed, 09 Dec 2026 10:00:00 GMT</pubDate></item>"
            for link in (url, second)) + "</channel></rss>").encode()
        calls = []

        class Source:
            def get(self, link, host, limit, accept):
                if link == "https://" + host + source["path"]:
                    return feed
                if link == "https://" + host + source["sitemap_path"]:
                    calls.append(link)
                    raise core.CollectionError("sitemap outage")
                return html.replace(url, link).encode()

        rows, report = publications.collect_publication_source(Source(), source, cfg, NOW, None, self.p)
        self.assertEqual(len(rows), 2)
        self.assertEqual(report["status"], "complete")
        self.assertEqual(calls, [])
        html = '<html lang="en"><meta property="og:url" content="' + url + '"></html>'
        with self.assertRaisesRegex(core.CollectionError, "sitemap outage"):
            publications.collect_publication_source(Source(), source, cfg, NOW, None, self.p)
        self.assertEqual(len(calls), 1)

    def test_dtd_rejected(self):
        xml = b'<!DOCTYPE rss [<!ENTITY x SYSTEM "file:///etc/passwd">]><rss><channel/></rss>'
        with self.assertRaisesRegex(core.CollectionError, "unsafe XML"):
            publications.parse_feed(xml, self.source, self.cfg, NOW)

    def test_literal_xml_declaration_text_is_not_a_dtd(self):
        feed = (f"<rss><channel><item><title>Concurrency</title><link>{self.url}</link>"
                "<description><![CDATA[Example: <!DOCTYPE html> <!ENTITY x>]]></description>"
                "</item></channel></rss>").encode()
        row, = publications.parse_feed(feed, self.source, self.cfg, NOW)
        self.assertEqual(row["url"], self.url)
        sitemap = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                   '<!-- Example: <!DOCTYPE html> <!ENTITY x> -->'
                   f"<url><loc>{self.url}</loc></url></urlset>").encode()
        self.assertEqual(publications.parse_sitemap(sitemap, self.source["host"], self.cfg), {self.url})
        for declaration in (b"<!DOCTYPE urlset>", b'<!DOCTYPE urlset SYSTEM "https://example.invalid/dtd">',
                            b'<!DOCTYPE urlset [<!ENTITY x "expanded">]>'):
            with self.subTest(declaration=declaration), self.assertRaisesRegex(core.CollectionError, "unsafe XML"):
                publications.parse_sitemap(declaration + sitemap, self.source["host"], self.cfg)

    def test_language_extensions_require_complete_sequences(self):
        for tag in ("en", "ko-KR", "en-x-a", "en-u-ca-gregory", "en-a-abc-x-a"):
            with self.subTest(valid=tag):
                self.assertTrue(publics.publication_language(tag, ["en", "ko"]))
        for tag in ("en-x", "en-u", "en-u-a", "en-a-b-abc", "en-u-ca-u-nu", "en-a-abc-x"):
            with self.subTest(invalid=tag):
                self.assertFalse(publics.publication_language(tag, ["en", "ko"]))
                result, reason = publications.verify_publication(Client(self.html(lang=tag)),
                                                                self.row, self.source, self.cfg, NOW)
                self.assertIsNone(result)
                self.assertEqual(reason, "page_language_not_confirmed")

    def test_unknown_feed_structure_fails(self):
        with self.assertRaisesRegex(core.CollectionError, "unexpected RSS"):
            publications.parse_feed(b"<html/>", self.source, self.cfg, NOW)

    def test_feed_structure_and_exact_byte_limit(self):
        data = b"<rss><channel/></rss>"
        self.cfg["max_feed_bytes"] = len(data)
        self.assertEqual(publications.parse_feed(data, self.source, self.cfg, NOW), [])
        with self.assertRaisesRegex(core.CollectionError, "invalid public XML encoding or size"):
            publications.parse_feed(data + b" ", self.source, self.cfg, NOW)
        self.cfg["max_feed_bytes"] = 4096
        for malformed in (b"<rss/>", b"<rss><channel/><channel/></rss>"):
            with self.assertRaisesRegex(core.CollectionError, "unexpected RSS structure"):
                publications.parse_feed(malformed, self.source, self.cfg, NOW)

    def test_empty_feed_is_not_parse_error(self):
        self.assertEqual(publications.parse_feed(b"<rss><channel/></rss>", self.source,
                                       self.cfg, NOW), [])

    def test_page_publication_evidence(self):
        row, reason = publications.verify_publication(Client(self.html()), self.row,
                                            self.source, self.cfg, NOW)
        self.assertIsNone(reason)
        self.assertEqual(row["published"], "2026-12-09T10:00:00+00:00")
        self.assertEqual(row["date_source"], "page_publication_metadata")

    def test_korean_page_labelled_not_english(self):
        row, reason = publications.verify_publication(Client(self.html(lang="ko-KR")), self.row,
                                            self.source, self.cfg, NOW)
        self.assertIsNone(reason)
        self.assertEqual(row["language_label"], "Article in Korean")
        self.assertEqual(row["language"], "ko-KR")

    def test_blog_rejects_korean_even_with_english_title(self):
        url = "https://blog.ox0.uk/korean/"
        row, reason = publications.verify_publication(Client(self.html(lang="ko-KR", canonical=url)),
                                            dict(self.row, url=url), self.blog,
                                            self.cfg, NOW)
        self.assertIsNone(row)
        self.assertEqual(reason, "page_language_not_allowed")

    def test_duplicate_page_evidence_rejected(self):
        for html in (self.html().replace('lang="en"', 'lang="ko" lang="en"'),
                     self.html().replace('rel="canonical"', 'rel="alternate" rel="canonical"')):
            row, reason = publications.verify_publication(Client(html), self.row, self.source, self.cfg, NOW)
            self.assertIsNone(row)
            self.assertEqual(reason, "ambiguous_page_metadata")

    def test_canonical_relation_uses_html_ascii_whitespace(self):
        url = "https://blog.ox0.uk/test/"
        for delimiter, accepted in ((" ", True), ("\t", True), ("\n", True), ("\f", True),
                                    ("\r", True), ("\u00a0", False), ("\u2003", False)):
            parser = publications.PageMeta()
            parser.feed('<link rel="alternate' + delimiter + 'canonical" href="' + url + '">')
            parser.close()
            self.assertEqual(parser.canonicals, [url] if accepted else [])

    def test_canonical_not_guessed(self):
        row, reason = publications.verify_publication(Client(self.html(canonical="https://ek.ox0.uk/other")),
                                            self.row, self.source, self.cfg, NOW)
        self.assertIsNone(row)
        self.assertEqual(reason, "canonical_not_confirmed")

    def test_quartz_og_and_sitemap_agreement(self):
        html = '<html lang="ko"><head><meta property="og:url" content="' + self.url + '"></head></html>'
        row, reason = publications.verify_publication(Client(html), self.row, self.source, self.cfg, NOW, {self.url})
        self.assertIsNone(reason)
        self.assertEqual(row["url_evidence"], "og_url_and_public_sitemap")
        self.assertEqual(row["language_label"], "Article in Korean")
        self.assertIsNone(row["published"])
        for sitemap in (None, set(), {"https://ek.ox0.uk/other"}):
            row, reason = publications.verify_publication(Client(html), self.row, self.source, self.cfg, NOW, sitemap)
            self.assertIsNone(row)
            self.assertEqual(reason, "canonical_not_confirmed")

    def test_explicit_conflicting_canonical_never_overridden(self):
        html = self.html(canonical="https://ek.ox0.uk/other").replace(
            "</head>", '<meta property="og:url" content="' + self.url + '"></head>')
        row, reason = publications.verify_publication(Client(html), self.row, self.source, self.cfg, NOW, {self.url})
        self.assertIsNone(row)
        self.assertEqual(reason, "canonical_not_confirmed")

    def test_blog_never_uses_og_sitemap_fallback(self):
        url = "https://blog.ox0.uk/test/"
        html = '<html lang="en"><meta property="og:url" content="' + url + '"></html>'
        row, reason = publications.verify_publication(Client(html), dict(self.row, url=url),
                                            self.blog, self.cfg, NOW, {url})
        self.assertIsNone(row)
        self.assertEqual(reason, "canonical_not_confirmed")

    def test_sitemap_is_bounded_same_origin_xml(self):
        start = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        entry = '<url><loc>' + self.url + '</loc></url>'
        data = (start + entry + '</urlset>').encode()
        self.assertEqual(publications.parse_sitemap(data, "ek.ox0.uk", self.cfg), {self.url})
        for invalid in ((start + entry + entry + '</urlset>').encode(),
                        data.replace(b"ek.ox0.uk", b"evil.example"),
                        b'<!DOCTYPE urlset>' + data):
            with self.assertRaises(core.CollectionError):
                publications.parse_sitemap(invalid, "ek.ox0.uk", self.cfg)

    def test_quartz_feed_date_is_not_publication_proof(self):
        row, reason = publications.verify_publication(Client(self.html(date=None)), self.row,
                                            self.source, self.cfg, NOW)
        self.assertIsNone(reason)
        self.assertIsNone(row["published"])
        self.assertEqual(row["date_source"], "feed_order_only")
        self.assertEqual(row["sort_at"], "2026-12-09T10:00:00+00:00")

    def test_quartz_feed_authority_rejected(self):
        from unittest.mock import patch
        for source in self.cfg["sources"]:
            if source["host"] == "blog.ox0.uk":
                continue
            bad = dict(source, date_authority="feed")
            with self.subTest(host=source["host"]), self.assertRaisesRegex(core.CollectionError, "date authority"):
                publications.verify_publication(Client(self.html(date=None)), self.row, bad, self.cfg, NOW)
            source["date_authority"] = "feed"
            try:
                with patch.object(core, "policy_load", return_value=self.p), \
                     self.assertRaisesRegex(core.CollectionError, "invalid feed policy"):
                    ac.load()
            finally:
                source["date_authority"] = "page_or_feed_order"

    def test_malformed_date_rejects_article_without_feed_fallback(self):
        for date in ("unknown", "2026-99-99T00:00:00Z"):
            result, reason = publications.verify_publication(Client(self.html(date=date)), self.row, self.source, self.cfg, NOW)
            self.assertIsNone(result)
            self.assertEqual(reason, "invalid_publication_date")
        result, reason = publications.verify_publication(Client(self.html()), self.row, self.source, self.cfg, NOW)
        self.assertIsNone(reason)
        self.assertIsNotNone(result)

    def test_abrupt_comment_cannot_hide_conflicting_canonical(self):
        prefix = '<html lang="en"><meta property="og:url" content="' + self.url + '">'
        conflict = '<link rel="canonical" href="https://ek.ox0.uk/other">'
        for opening in ("<!-->", "<!--->", "<!-- text --!>", "<!-- text -- >"):
            result, reason = publications.verify_publication(Client(prefix + opening + conflict + "<!-- ordinary --></html>"), self.row, self.source, self.cfg, NOW, {self.url})
            self.assertIsNone(result)
            self.assertEqual(reason, "ambiguous_page_metadata")
        result, reason = publications.verify_publication(Client(prefix + "<!-- ordinary --></html>"), self.row, self.source, self.cfg, NOW, {self.url})
        self.assertIsNone(reason)
        self.assertEqual(result["url_evidence"], "og_url_and_public_sitemap")

    def test_publisher_rss_date(self):
        source = self.blog
        url = "https://blog.ox0.uk/real-english/"
        row = dict(self.row, source=self.blog["name"], url=url)
        result, reason = publications.verify_publication(Client(self.html(canonical=url, date=None)),
                                               row, source, self.cfg, NOW)
        self.assertIsNone(reason)
        self.assertEqual(result["date_source"], "publisher_rss_pubdate")

    def test_latest_diversity_and_determinism(self):
        rows = [
            {"source": "Writing", "url": "https://blog.ox0.uk/new/", "published": PAST},
            {"source": "Writing", "url": "https://blog.ox0.uk/old/", "published": "2026-12-01T00:00:00Z"},
            {"source": "Research", "url": "https://r2a.ox0.uk/note", "published": "2026-12-08T00:00:00Z"},
        ]
        result = ranking.latest_rank(rows, 3)
        self.assertEqual([row["url"] for row in result], [rows[0]["url"], rows[2]["url"]])
        self.assertEqual(result, ranking.latest_rank(list(reversed(rows)), 3))


class PortfolioTest(unittest.TestCase):
    def policy(self):
        p = ac.load()
        cfg = p["advanced"]["portfolio"]
        cfg.update(slots=3, min_score=6,
                   weights={"documented": 2, "stable_release": 4, "adoption": 1},
                   star_thresholds=[1, 10, 50, 100], max_adoption_band=4)
        cfg["marketplace"]["download_thresholds"] = [100, 500, 1000, 5000]
        return p

    def test_stable_release_and_adoption(self):
        p = self.policy()
        rows = [
            {"id": 1, "documented": True, "stable_release": True, "stars": 10},
            {"id": 2, "documented": True, "stable_release": False, "stars": 1000},
            {"id": 3, "documented": False, "stable_release": True, "stars": 1000},
            {"id": 4, "documented": True, "stable_release": False, "stars": None},
            {"id": 5, "documented": True, "stable_release": True, "stars": None},
        ]
        ranked = ranking.featured_rank(p, rows)
        self.assertEqual([x["id"] for x in ranked], [1, 5])
        self.assertEqual(ranked[0]["score"], 8)
        self.assertEqual(ranked[1]["score"], 6)
        self.assertIsNone(ranked[-1]["stars"])
        self.assertIn("adoption unverified", ranked[-1]["reasons"])

    def test_stable_distribution_parity_no_double_count(self):
        p = self.policy()
        m = {"channel": "JetBrains Marketplace", "version": "1.0"}
        rows = [
            {"id": 1, "documented": True, "stable_release": True, "stars": 0},
            {"id": 2, "documented": True, "stable_release": False, "marketplace": m, "stars": 0},
            {"id": 3, "documented": True, "stable_release": True, "marketplace": m, "stars": 0},
        ]
        self.assertEqual([x["score"] for x in ranking.featured_rank(p, rows)], [6, 6, 6])

    def test_adoption_uses_max_band_not_sum(self):
        p = self.policy()
        row = {"id": 1, "documented": True, "stable_release": True,
               "stars": 10, "marketplace": {"downloads": 1632}}
        result = ranking.featured_rank(p, [row])[0]
        self.assertEqual(result["score"], 9)  # 2 documentation + 4 maturity + max(2, 3)
        row["stars"] = 100
        self.assertEqual(ranking.featured_rank(p, [row])[0]["score"], 10)

    def test_focus_only_breaks_ties(self):
        p = self.policy()
        rows = [{"id": i, "documented": True, "stable_release": True, "stars": 0}
                for i in (1, 2)]
        self.assertEqual([x["id"] for x in ranking.featured_rank(p, rows, [1])], [2, 1])
        rows[0]["stars"] = 100
        self.assertEqual([x["id"] for x in ranking.featured_rank(p, rows, [1])], [1, 2])


class FixAPI:
    SHA = "a" * 40

    def __init__(self, body="Fixes #12", merged=True, repo="upstream/product",
                 confirmed=True, merge_sha=None, closure_date=PAST,
                 merged_at="2026-12-09T00:00:00Z"):
        self.body, self.merged, self.repo = body, merged, repo
        self.confirmed = confirmed
        self.merge_sha = self.SHA if merge_sha is None else merge_sha
        self.closure_date, self.merged_at = closure_date, merged_at

    def issue_closure(self, repo, number):
        base = "https://github.com/" + repo
        pr_repo = {"nameWithOwner": self.repo, "isPrivate": False, "visibility": "PUBLIC"}
        closer = {"__typename": "PullRequest", "number": 30,
                  "url": "https://github.com/" + self.repo + "/pull/30",
                  "merged": self.merged, "mergedAt": self.merged_at,
                  "repository": pr_repo, "mergeCommit": {"oid": self.merge_sha}}
        return {"nameWithOwner": repo, "isPrivate": False, "visibility": "PUBLIC",
                "issue": {"number": number, "url": base + "/issues/" + str(number),
                          "createdAt": "2025-01-01T00:00:00Z",
                          "closedAt": self.closure_date, "state": "CLOSED", "stateReason": "COMPLETED",
                          "timelineItems": {"nodes": [{"__typename": "ClosedEvent",
                              "createdAt": self.closure_date,
                              "closer": closer if self.confirmed else None}]}}}


class ImpactTest(unittest.TestCase):
    def setUp(self):
        self.cfg = ac.load()["advanced"]["impact"]
        self.cfg["recent_fix_days"] = 2
        self.issue = {"number": 12, "state": "closed", "state_reason": "completed",
                      "created_at": "2025-01-01T00:00:00Z", "closed_at": PAST}

    def test_explicit_fix(self):
        for body in ("Fixes #12", "", "Edited after merge", "Related to #12"):
            with self.subTest(body=body):
                result = contributions.verified_fix(FixAPI(), "upstream/product", dict(self.issue, body=body), NOW, self.cfg)
                self.assertEqual(result["fix_url"], "https://github.com/upstream/product/pull/30")

    def test_unconfirmed_closing_text_never_proves_fix(self):
        for body in ("Fixes #12", "Fixes #123", "Fixes other/project#12",
                     "    Fixes #12", "<!--\nFixes #12\n-->", "~~~\nFixes #12\n~~~",
                     "Related to #12\n\n\x60example\nFixes #12\n\x60",
                     '[example]: /guide "Example\nFixes #12\ntext"',
                     "Related to #12\n\n    <!--\n\n~~~\n-->\nFixes #12\n~~~",
                     "~~~python\u2028~~~\nFixes #12\n~~~",
                     "~~~\n~~~\u00a0\nFixes #12\n~~~",
                     "- ~~~\n  Fixes #12\n  ~~~", "<pre>\nFixes #12\n</pre>",
                     " " * 65536 + "Fixes #12"):
            with self.subTest(body=body[:80]):
                self.assertIsNone(contributions.verified_fix(FixAPI(confirmed=False), "upstream/product",
                                                  dict(self.issue, body=body), NOW, self.cfg))

    def test_closer_must_identify_same_repository_merged_pr(self):
        for api in (FixAPI(merged=False), FixAPI(repo="another/project"),
                    FixAPI(merged_at="2026-12-10T00:00:00Z")):
            with self.subTest(api=vars(api)):
                self.assertIsNone(contributions.verified_fix(api, "upstream/product", self.issue, NOW, self.cfg))

    def test_latest_closure_event_and_visibility_must_match(self):
        from copy import deepcopy
        from unittest.mock import patch
        api = FixAPI()
        original = api.issue_closure("upstream/product", 12)
        for kind in ("missing", "commit", "project", "no_merge_commit", "delayed_event"):
            with self.subTest(kind=kind):
                data = deepcopy(original)
                nodes = data["issue"]["timelineItems"]["nodes"]
                if kind == "missing":
                    nodes.clear()
                elif kind in ("commit", "project"):
                    nodes[0]["closer"] = {"__typename": "Commit" if kind == "commit" else "ProjectV2"}
                elif kind == "no_merge_commit":
                    nodes[0]["closer"]["mergeCommit"] = None
                else:
                    nodes[0]["createdAt"] = "2026-12-09T10:00:01Z"
                with patch.object(api, "issue_closure", return_value=data):
                    result = contributions.verified_fix(api, "upstream/product", self.issue, NOW, self.cfg)
                self.assertEqual(result is not None, kind == "delayed_event")
        for kind in ("reopened", "stale_event", "ambiguous", "changed_state", "wrong_issue",
                     "private_repository", "private_pr", "bad_sha", "wrong_url"):
            with self.subTest(kind=kind):
                data = deepcopy(original)
                nodes = data["issue"]["timelineItems"]["nodes"]
                if kind == "reopened":
                    nodes[0]["__typename"] = "ReopenedEvent"
                elif kind == "stale_event":
                    nodes[0]["createdAt"] = "2026-12-08T10:00:00Z"
                elif kind == "ambiguous":
                    nodes.append(deepcopy(nodes[0]))
                elif kind == "changed_state":
                    data["issue"]["closedAt"] = "2026-12-08T10:00:00Z"
                elif kind == "wrong_issue":
                    data["issue"]["number"] = True
                elif kind == "private_repository":
                    data["visibility"] = "PRIVATE"
                elif kind == "private_pr":
                    nodes[0]["closer"]["repository"]["isPrivate"] = True
                elif kind == "bad_sha":
                    nodes[0]["closer"]["mergeCommit"]["oid"] = "invalid"
                elif kind == "wrong_url":
                    nodes[0]["closer"]["url"] = "https://github.com/another/project/pull/30"
                with patch.object(api, "issue_closure", return_value=data), self.assertRaises(core.CollectionError):
                    contributions.verified_fix(api, "upstream/product", self.issue, NOW, self.cfg)

    def test_closed_not_planned_not_fix(self):
        self.issue["state_reason"] = "not_planned"
        self.assertIsNone(contributions.verified_fix(FixAPI(), "upstream/product", self.issue,
                                          NOW, self.cfg))

    def test_short_report_not_notable(self):
        cfg = {"min_body_chars": 20,
               "signals": {"bug": {"pattern": "Bug report", "points": 2}}}
        self.assertEqual(ranking.evidence_score("Bug report", cfg), (0, []))
        self.assertEqual(ranking.evidence_score("Bug report" + " " * 10, cfg), (2, ["bug"]))

    def test_evidence_signals_not_raw_body(self):
        body = ("Steps to reproduce. Expected result. Actual result. Root cause. "
                "Measurement: 20 MiB. Environment: Linux. " * 4)
        cfg = {"min_body_chars": 30, "signals": {
            "reproduction": {"pattern": r"steps to reproduce", "points": 2},
            "measurement": {"pattern": r"\d+ MiB", "points": 3},
            "unmatched": {"pattern": "unrelated signal", "points": 9},
        }}
        score, reasons = ranking.evidence_score(body, cfg)
        self.assertEqual(score, 5)
        self.assertEqual(reasons, ["measurement", "reproduction"])
        self.assertNotIn(body, str(reasons))

    def test_outcome_and_upstream_diversity(self):
        self.cfg.update(report_slots=2, outcome_slots=1, min_score=6)
        rows = [
            {"repo": "a/project", "url": "a/1", "kind": "upstream_fix", "score": 2,
             "created": PAST, "outcome_at": PAST, "fix": {"fix_url": "a/2"}},
            {"repo": "a/project", "url": "a/3", "kind": "report", "score": 20, "created": PAST},
            {"repo": "b/project", "url": "b/1", "kind": "report", "score": 8, "created": PAST},
            {"repo": "b/project", "url": "b/2", "kind": "report", "score": 7, "created": PAST},
            {"repo": "c/project", "url": "c/1", "kind": "report", "score": 6, "created": PAST},
            {"repo": "d/project", "url": "d/1", "kind": "report", "score": 1, "created": PAST},
        ]
        self.assertEqual([r["url"] for r in ranking.impact_rank(rows, self.cfg)],
                         ["a/1", "b/1", "c/1"])

    def test_merged_pr_is_distinguished_from_report(self):
        rows = [{"repo": "a/project", "url": "a/1", "kind": "merged_pr",
                 "score": 0, "created": PAST, "outcome_at": PAST}]
        self.assertEqual(ranking.impact_rank(rows, self.cfg)[0]["kind"], "merged_pr")


if __name__ == "__main__":
    unittest.main()
