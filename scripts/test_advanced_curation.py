"""Offline independent tests for advanced public curation."""
from datetime import datetime, timezone
import unittest

import advanced_curation as ac
import focus_curation as fc


NOW = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
PAST = "2026-12-09T10:00:00Z"


class Client:
    def __init__(self, html):
        self.html = html

    def get(self, url, host, limit, accept):
        if not ac.public_url(url, host):
            raise AssertionError("unsafe URL requested")
        return self.html.encode("utf-8")


class PublicationTest(unittest.TestCase):
    def setUp(self):
        self.p = ac.load()
        self.cfg = self.p["advanced"]["publications"]
        self.source = self.cfg["sources"][0]
        self.url = "https://ek.ox0.uk/concepts/test"
        self.row = {"source": "Knowledge", "title": "Concurrency", "url": self.url,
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
        ):
            with self.subTest(url=url):
                self.assertIsNone(ac.public_url(url, "ek.ox0.uk"))
        self.assertEqual(ac.public_url(self.url, "ek.ox0.uk"), self.url)

    def test_title_policy(self):
        for text in ("한글 제목", "English 한글", "<script>hello</script>",
                     "stats.ox0.uk", "no\u202eevil"):
            self.assertIsNone(ac.english_title(text, 100))
        self.assertEqual(ac.english_title("  Rust — reliability  ", 100), "Rust — reliability")

    def test_rss_plain_projection(self):
        xml = b"""<rss version="2.0"><channel>
            <item><title>Concurrency</title><link>https://ek.ox0.uk/concepts/test</link>
            <pubDate>Wed, 09 Dec 2026 10:00:00 GMT</pubDate>
            <description>RAW BODY</description></item>
            <item><title>Foreign source</title><link>https://evil.example/a</link>
            <pubDate>Wed, 09 Dec 2026 10:00:00 GMT</pubDate></item>
            <item><title>Undated</title><link>https://ek.ox0.uk/undated</link></item>
            </channel></rss>"""
        rows = ac.parse_feed(xml, self.source, self.cfg, NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "Concurrency")
        self.assertNotIn("RAW BODY", str(rows))

    def test_dtd_rejected(self):
        xml = b'<!DOCTYPE rss [<!ENTITY x SYSTEM "file:///etc/passwd">]><rss><channel/></rss>'
        with self.assertRaisesRegex(fc.CollectionError, "unsafe XML"):
            ac.parse_feed(xml, self.source, self.cfg, NOW)

    def test_unknown_feed_structure_fails(self):
        with self.assertRaisesRegex(fc.CollectionError, "unexpected RSS"):
            ac.parse_feed(b"<html/>", self.source, self.cfg, NOW)

    def test_empty_feed_is_not_parse_error(self):
        self.assertEqual(ac.parse_feed(b"<rss><channel/></rss>", self.source,
                                       self.cfg, NOW), [])

    def test_page_publication_evidence(self):
        row, reason = ac.verify_publication(Client(self.html()), self.row,
                                            self.source, self.cfg, NOW)
        self.assertIsNone(reason)
        self.assertEqual(row["published"], "2026-12-09T10:00:00+00:00")
        self.assertEqual(row["date_source"], "page_publication_metadata")

    def test_korean_page_labelled_not_english(self):
        row, reason = ac.verify_publication(Client(self.html(lang="ko-KR")), self.row,
                                            self.source, self.cfg, NOW)
        self.assertIsNone(reason)
        self.assertEqual(row["language_label"], "Article in Korean")
        self.assertEqual(row["language"], "ko-KR")

    def test_blog_rejects_korean_even_with_english_title(self):
        url = "https://blog.ox0.uk/korean/"
        row, reason = ac.verify_publication(Client(self.html(lang="ko-KR", canonical=url)),
                                            dict(self.row, url=url), self.cfg["sources"][2],
                                            self.cfg, NOW)
        self.assertIsNone(row)
        self.assertEqual(reason, "page_language_not_allowed")

    def test_duplicate_page_evidence_rejected(self):
        for html in (self.html().replace('lang="en"', 'lang="ko" lang="en"'),
                     self.html().replace('rel="canonical"', 'rel="alternate" rel="canonical"')):
            row, reason = ac.verify_publication(Client(html), self.row, self.source, self.cfg, NOW)
            self.assertIsNone(row)
            self.assertEqual(reason, "ambiguous_page_metadata")

    def test_canonical_not_guessed(self):
        row, reason = ac.verify_publication(Client(self.html(canonical="https://ek.ox0.uk/other")),
                                            self.row, self.source, self.cfg, NOW)
        self.assertIsNone(row)
        self.assertEqual(reason, "canonical_not_confirmed")

    def test_quartz_og_and_sitemap_agreement(self):
        html = '<html lang="ko"><head><meta property="og:url" content="' + self.url + '"></head></html>'
        row, reason = ac.verify_publication(Client(html), self.row, self.source, self.cfg, NOW, {self.url})
        self.assertIsNone(reason)
        self.assertEqual(row["url_evidence"], "og_url_and_public_sitemap")
        self.assertEqual(row["language_label"], "Article in Korean")
        self.assertIsNone(row["published"])
        for sitemap in (None, set(), {"https://ek.ox0.uk/other"}):
            row, reason = ac.verify_publication(Client(html), self.row, self.source, self.cfg, NOW, sitemap)
            self.assertIsNone(row)
            self.assertEqual(reason, "canonical_not_confirmed")

    def test_explicit_conflicting_canonical_never_overridden(self):
        html = self.html(canonical="https://ek.ox0.uk/other").replace(
            "</head>", '<meta property="og:url" content="' + self.url + '"></head>')
        row, reason = ac.verify_publication(Client(html), self.row, self.source, self.cfg, NOW, {self.url})
        self.assertIsNone(row)
        self.assertEqual(reason, "canonical_not_confirmed")

    def test_blog_never_uses_og_sitemap_fallback(self):
        url = "https://blog.ox0.uk/test/"
        html = '<html lang="en"><meta property="og:url" content="' + url + '"></html>'
        row, reason = ac.verify_publication(Client(html), dict(self.row, url=url),
                                            self.cfg["sources"][2], self.cfg, NOW, {url})
        self.assertIsNone(row)
        self.assertEqual(reason, "canonical_not_confirmed")

    def test_sitemap_is_bounded_same_origin_xml(self):
        start = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        entry = '<url><loc>' + self.url + '</loc></url>'
        data = (start + entry + '</urlset>').encode()
        self.assertEqual(ac.parse_sitemap(data, "ek.ox0.uk", self.cfg), {self.url})
        for invalid in ((start + entry + entry + '</urlset>').encode(),
                        data.replace(b"ek.ox0.uk", b"evil.example"),
                        b'<!DOCTYPE urlset>' + data):
            with self.assertRaises(fc.CollectionError):
                ac.parse_sitemap(invalid, "ek.ox0.uk", self.cfg)

    def test_quartz_feed_date_is_not_publication_proof(self):
        row, reason = ac.verify_publication(Client(self.html(date=None)), self.row,
                                            self.source, self.cfg, NOW)
        self.assertIsNone(reason)
        self.assertIsNone(row["published"])
        self.assertEqual(row["date_source"], "feed_order_only")
        self.assertEqual(row["sort_at"], "2026-12-09T10:00:00+00:00")

    def test_publisher_rss_date(self):
        source = self.cfg["sources"][2]
        url = "https://blog.ox0.uk/real-english/"
        row = dict(self.row, source="Writing", url=url)
        result, reason = ac.verify_publication(Client(self.html(canonical=url, date=None)),
                                               row, source, self.cfg, NOW)
        self.assertIsNone(reason)
        self.assertEqual(result["date_source"], "publisher_rss_pubdate")

    def test_latest_diversity_and_determinism(self):
        rows = [
            {"source": "Writing", "url": "https://blog.ox0.uk/new/", "published": PAST},
            {"source": "Writing", "url": "https://blog.ox0.uk/old/", "published": "2026-12-01T00:00:00Z"},
            {"source": "Research", "url": "https://r2a.ox0.uk/note", "published": "2026-12-08T00:00:00Z"},
        ]
        result = ac.latest_rank(rows, 3)
        self.assertEqual([row["url"] for row in result], [rows[0]["url"], rows[2]["url"]])
        self.assertEqual(result, ac.latest_rank(list(reversed(rows)), 3))


class PortfolioTest(unittest.TestCase):
    def test_stable_release_and_adoption(self):
        p = ac.load()
        rows = [
            {"id": 1, "documented": True, "stable_release": True, "stars": 10},
            {"id": 2, "documented": True, "stable_release": False, "stars": 1000},
            {"id": 3, "documented": False, "stable_release": True, "stars": 1000},
            {"id": 4, "documented": True, "stable_release": False, "stars": None},
        ]
        ranked = ac.featured_rank(p, rows)
        self.assertEqual([x["id"] for x in ranked], [1, 2, 4])
        self.assertEqual(ranked[0]["score"], 8)
        self.assertEqual(ranked[1]["score"], 6)
        self.assertIsNone(ranked[-1]["stars"])
        self.assertIn("adoption unverified", ranked[-1]["reasons"])

    def test_stable_distribution_parity_no_double_count(self):
        p = ac.load()
        m = {"channel": "JetBrains Marketplace", "version": "1.0"}
        rows = [
            {"id": 1, "documented": True, "stable_release": True, "stars": 0},
            {"id": 2, "documented": True, "stable_release": False, "marketplace": m, "stars": 0},
            {"id": 3, "documented": True, "stable_release": True, "marketplace": m, "stars": 0},
        ]
        self.assertEqual([x["score"] for x in ac.featured_rank(p, rows)], [6, 6, 6])

    def test_adoption_uses_max_band_not_sum(self):
        p = ac.load()
        row = {"id": 1, "documented": True, "stable_release": True,
               "stars": 10, "marketplace": {"downloads": 1632}}
        result = ac.featured_rank(p, [row])[0]
        self.assertEqual(result["score"], 9)  # 2 documentation + 4 maturity + max(2, 3)

    def test_focus_only_breaks_ties(self):
        p = ac.load()
        rows = [{"id": i, "documented": True, "stable_release": True, "stars": 0}
                for i in (1, 2)]
        self.assertEqual([x["id"] for x in ac.featured_rank(p, rows, [1])], [2, 1])


class FixAPI:
    def __init__(self, body="Fixes #12", merged=True, repo="upstream/product"):
        self.body, self.merged, self.repo = body, merged, repo

    def pages(self, path):
        return [{"event": "cross-referenced", "source": {"issue": {
            "number": 30, "repository_url": fc.API + "/repos/" + self.repo,
            "pull_request": {"url": fc.API + "/repos/" + self.repo + "/pulls/30"}}}}]

    def get(self, path):
        return {"number": 30, "base": {"repo": {"full_name": self.repo}},
                "merged": self.merged, "merged_at": "2026-12-09T00:00:00Z",
                "body": self.body}


class ImpactTest(unittest.TestCase):
    def setUp(self):
        self.cfg = ac.load()["advanced"]["impact"]
        self.issue = {"number": 12, "state": "closed", "state_reason": "completed",
                      "created_at": "2025-01-01T00:00:00Z", "closed_at": PAST}

    def test_explicit_fix(self):
        result = ac.verified_fix(FixAPI(), "upstream/product", self.issue, NOW, self.cfg)
        self.assertEqual(result["fix_url"], "https://github.com/upstream/product/pull/30")

    def test_unmerged_and_generic_reference_not_fix(self):
        for api in (FixAPI(merged=False), FixAPI("Related to #12"),
                    FixAPI("Fixes #123"), FixAPI("Fixes other/project#12"),
                    FixAPI("    Fixes #12"), FixAPI("<!--\nFixes #12\n-->"),
                    FixAPI("~~~\nFixes #12\n~~~"), FixAPI(repo="another/project")):
            with self.subTest(api=api.body):
                self.assertIsNone(ac.verified_fix(api, "upstream/product", self.issue,
                                                  NOW, self.cfg))

    def test_closing_reference_requires_complete_token(self):
        for ref in ("#12", "upstream/product#12", "https://github.com/upstream/product/issues/12"):
            for suffix in ("", ".", ", then", " next"):
                with self.subTest(ref=ref, suffix=suffix):
                    self.assertIsNotNone(ac.verified_fix(FixAPI("Fixes " + ref + suffix),
                                                         "upstream/product", self.issue, NOW, self.cfg))
            for suffix in ("3", "-extra", "/comments", ".extra", "?foo=bar", "#comment", "%2f"):
                with self.subTest(ref=ref, suffix=suffix):
                    self.assertIsNone(ac.verified_fix(FixAPI("Related to #12\nFixes " + ref + suffix),
                                                      "upstream/product", self.issue, NOW, self.cfg))

    def test_unclosed_fence_does_not_prove_fix(self):
        for body in ("~~~\nFixes #12", "\x60\x60\x60\x60\n\x60\x60\x60\nFixes #12",
                     "~~~\n\x60\x60\x60\nFixes #12", "<!--\nFixes #12"):
            self.assertIsNone(ac.verified_fix(FixAPI(body), "upstream/product", self.issue, NOW, self.cfg))
        self.assertIsNotNone(ac.verified_fix(FixAPI("~~~\nexample\n~~~\nFixes #12"),
                                             "upstream/product", self.issue, NOW, self.cfg))

    def test_markdown_line_endings_and_fence_suffixes(self):
        for separator in ("\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"):
            body = "Related to #12\n\n~~~python" + separator + "~~~\nFixes #12\n~~~"
            with self.subTest(separator=separator):
                self.assertIsNone(ac.verified_fix(FixAPI(body), "upstream/product",
                                                  self.issue, NOW, self.cfg))
        for suffix in ("\u00a0", "\u2003", "\u202f", "\v", "\f"):
            body = "~~~\n~~~" + suffix + "\nFixes #12\n~~~"
            with self.subTest(suffix=suffix):
                self.assertIsNone(ac.verified_fix(FixAPI(body), "upstream/product",
                                                  self.issue, NOW, self.cfg))
        for newline in ("\n", "\r\n", "\r"):
            for suffix in ("", " ", "\t", " \t"):
                body = newline.join(("~~~", "example", "~~~" + suffix, "Fixes #12"))
                with self.subTest(newline=newline, suffix=suffix):
                    self.assertIsNotNone(ac.verified_fix(FixAPI(body), "upstream/product",
                                                         self.issue, NOW, self.cfg))

    def test_multiline_code_spans_do_not_prove_fix(self):
        for body in ("Related to #12\n\n\x60example\nFixes #12\n\x60",
                     "example \x60\x60code\nFixes #12\n\x60\x60",
                     "example \x60\x60code\nFixes #12\n\x60",
                     "example \x60code\nFixes #12",
                     "example \x60\x60a \x60 b\nFixes #12\n\x60\x60",
                     "example \\\x60 literal \x60code\nFixes #12\n\x60",
                     "\x60\x60\x60example\x60\x60\x60\nFixes #12",
                     "\x60x\x60Fixes #12",
                     "<pre>\nFixes #12\n</pre>",
                     "<code>\nFixes #12\n</code>"):
            with self.subTest(body=body):
                self.assertIsNone(ac.verified_fix(FixAPI(body), "upstream/product",
                                                  self.issue, NOW, self.cfg))

    def test_unambiguous_inline_code_and_comments_preserve_plain_closing(self):
        for body in ("Fixes #12",
                     "Example \x60foo\x60\nFixes #12",
                     "Example \x60\x60a \x60 b\x60\x60\nFixes #12",
                     "Example \x60<!-- not a comment -->\x60\nFixes #12",
                     "<!-- \x60unmatched -->\nFixes #12",
                     "~~~\n\x60unmatched\n~~~\nFixes #12",
                     "Fixes #12 after \x60code\x60",
                     "Example \x60<pre>\x60\nFixes #12"):
            with self.subTest(body=body):
                self.assertIsNotNone(ac.verified_fix(FixAPI(body), "upstream/product",
                                                     self.issue, NOW, self.cfg))

    def test_closed_not_planned_not_fix(self):
        self.issue["state_reason"] = "not_planned"
        self.assertIsNone(ac.verified_fix(FixAPI(), "upstream/product", self.issue,
                                          NOW, self.cfg))

    def test_short_report_not_notable(self):
        self.assertEqual(ac.evidence_score("Bug report", self.cfg), (0, []))

    def test_evidence_signals_not_raw_body(self):
        body = ("Steps to reproduce. Expected result. Actual result. Root cause. "
                "Measurement: 20 MiB. Environment: Linux. " * 4)
        score, reasons = ac.evidence_score(body, self.cfg)
        self.assertGreaterEqual(score, self.cfg["min_score"])
        self.assertIn("reproduction", reasons)
        self.assertIn("measurement", reasons)
        self.assertNotIn(body, str(reasons))

    def test_outcome_and_upstream_diversity(self):
        rows = [
            {"repo": "a/project", "url": "a/1", "kind": "upstream_fix", "score": 2,
             "created": PAST, "outcome_at": PAST, "fix": {"fix_url": "a/2"}},
            {"repo": "a/project", "url": "a/3", "kind": "report", "score": 20, "created": PAST},
            {"repo": "b/project", "url": "b/1", "kind": "report", "score": 8, "created": PAST},
            {"repo": "b/project", "url": "b/2", "kind": "report", "score": 7, "created": PAST},
            {"repo": "c/project", "url": "c/1", "kind": "report", "score": 6, "created": PAST},
            {"repo": "d/project", "url": "d/1", "kind": "report", "score": 1, "created": PAST},
        ]
        self.assertEqual([r["url"] for r in ac.impact_rank(rows, self.cfg)],
                         ["a/1", "b/1", "c/1"])

    def test_merged_pr_is_distinguished_from_report(self):
        rows = [{"repo": "a/project", "url": "a/1", "kind": "merged_pr",
                 "score": 0, "created": PAST, "outcome_at": PAST}]
        self.assertEqual(ac.impact_rank(rows, self.cfg)[0]["kind"], "merged_pr")


if __name__ == "__main__":
    unittest.main()
