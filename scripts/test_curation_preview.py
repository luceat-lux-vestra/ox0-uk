"""Independent snapshot/renderer tests; no live network access."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import advanced_curation as ac
import curation_preview as cp
import focus_curation as fc
import validate_site as vs


NOW = datetime(2026, 12, 10, 9, tzinfo=timezone.utc)
STAMP = NOW.isoformat()


def fixture(p):
    ident = next(i for i, row in cp.catalogue(p).items() if row["name"] == "MarkFlow")
    sections = {
        "focus": [{**cp.project_card(p, ident, "focus"), "completed": 5, "active_days": 3}],
        "featured": [{**cp.project_card(p, ident, "featured"), "channels": ["JetBrains Marketplace"]}],
        "latest": [
            {"source": "Knowledge", "title": "Backlog depth vs age", "url": "https://ek.ox0.uk/concepts/backlog-depth-vs-age",
             "language": "ko", "published": None, "date_source": "feed_order_only",
             "url_evidence": "og_url_and_public_sitemap"},
            {"source": "Writing", "title": "Rust & reliability", "url": "https://blog.ox0.uk/article-en/",
             "language": "en", "published": STAMP, "date_source": "page_publication_metadata",
             "url_evidence": "canonical"},
        ],
        "notable": [{"repo": "upstream/project", "number": 12, "kind": "upstream_fix",
                     "title": "Fix resource cleanup & lifecycle", "url": "https://github.com/upstream/project/issues/12",
                     "created": "2026-11-01T00:00:00Z", "outcome_at": STAMP,
                     "fix_url": "https://github.com/upstream/project/pull/30"}],
    }
    return {"schema": 1, "policy_sha256": cp.digest(p), "as_of": STAMP,
            "selection": {"selected": [ident], "challenge": None, "date": NOW.date().isoformat()},
            "sections": sections, "content_sha256": cp.digest(sections)}


def rehash(s):
    s["content_sha256"] = cp.digest(s["sections"])
    return s


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.p = ac.load()
        self.s = fixture(self.p)
        self.template = cp.TEMPLATE.read_text(encoding="utf-8")

    def test_deterministic_render_and_escaped_text(self):
        first = cp.render(self.p, self.s, NOW, self.template)
        self.assertEqual(first, cp.render(self.p, self.s, NOW + timedelta(minutes=1), self.template))
        self.assertIn("Rust &amp; reliability", first)
        self.assertIn("Article in Korean", first)
        self.assertIn("Verified upstream fix", first)
        self.assertIn('href="https://github.com/upstream/project/pull/30"', first)
        self.assertIn("Latest Updates", first)
        self.assertNotIn("<!-- CURATION:", first)
        self.assertNotIn("feed_order_only", first)

    def test_title_normalization_only_for_slug_shaped_quartz_titles(self):
        self.assertEqual(cp.display_title("backlog-depth-vs-age", "ek.ox0.uk"), "Backlog depth vs age")
        self.assertEqual(cp.display_title("Rust & Reliability", "blog.ox0.uk"), "Rust & Reliability")
        self.assertEqual(cp.display_title("end-to-end-slo", "blog.ox0.uk"), "end-to-end-slo")

    def test_renamed_sources_preserve_origin_behavior_and_render(self):
        self.p["advanced"]["publications"]["sources"][0]["name"] = "Notes"
        self.p["advanced"]["publications"]["sources"][2]["name"] = "Articles"
        with patch.object(fc, "policy_load", return_value=self.p):
            self.assertEqual(ac.load(), self.p)
        self.s["policy_sha256"] = cp.digest(self.p)
        rows = self.s["sections"]["latest"]
        rows[0].update(source="Notes", title="backlog-depth-vs-age")
        rows[1].update(source="Articles", title="end-to-end-slo")
        self.s["sections"]["latest"] = cp.latest_cards(self.p, rows)
        html = cp.render(self.p, rehash(self.s), NOW, self.template)
        self.assertIn('aria-hidden="true">▱</span>', html)
        self.assertIn('aria-hidden="true">✎</span>', html)
        self.assertIn("<small>Notes</small><strong>Backlog depth vs age</strong>", html)
        self.assertIn("<small>Articles</small><strong>end-to-end-slo</strong>", html)

    def test_invalid_source_display_name_rejected_in_policy_and_snapshot(self):
        source = self.p["advanced"]["publications"]["sources"][0]
        for name in ("", " Notes ", "한국어", "<b>Notes</b>", "stats.ox0.uk"):
            with self.subTest(name=name):
                source["name"] = name
                with patch.object(fc, "policy_load", return_value=self.p), \
                     self.assertRaisesRegex(fc.CollectionError, "invalid publication display name"):
                    ac.load()
                self.s["policy_sha256"] = cp.digest(self.p)
                self.s["sections"]["latest"][0]["source"] = name
                with self.assertRaises(fc.CollectionError):
                    cp.validate_snapshot(self.p, rehash(self.s), NOW)

    def test_snapshot_tamper_digest_and_unknown_fields(self):
        bad = deepcopy(self.s)
        bad["sections"]["focus"][0]["completed"] = 10
        with self.assertRaisesRegex(fc.CollectionError, "digest mismatch"):
            cp.validate_snapshot(self.p, bad, NOW)
        bad = deepcopy(self.s)
        bad["sections"]["latest"][0]["body"] = "not allowed"
        with self.assertRaisesRegex(fc.CollectionError, "unexpected snapshot fields"):
            cp.validate_snapshot(self.p, rehash(bad), NOW)

    def test_untrusted_text_and_links_even_with_recomputed_hash(self):
        for key, value in (("title", "<script>alert(1)</script>"),
                           ("url", "https://ek.ox0.uk@evil.example/x"),
                           ("url", "https://stats.ox0.uk/secret"),
                           ("title", "한국어")):
            bad = deepcopy(self.s)
            bad["sections"]["latest"][0][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(fc.CollectionError):
                cp.render(self.p, rehash(bad), NOW, self.template)

    def test_unverified_publication_date_rejected(self):
        bad = deepcopy(self.s)
        bad["sections"]["latest"][0]["published"] = STAMP
        with self.assertRaisesRegex(fc.CollectionError, "invalid publication date"):
            cp.validate_snapshot(self.p, rehash(bad), NOW)

    def test_blog_requires_english_and_canonical(self):
        for key, value in (("language", "ko"), ("url_evidence", "og_url_and_public_sitemap")):
            bad = deepcopy(self.s)
            bad["sections"]["latest"][1][key] = value
            with self.assertRaises(fc.CollectionError):
                cp.validate_snapshot(self.p, rehash(bad), NOW)

    def test_notable_title_uses_impact_limit_independently(self):
        self.p["advanced"]["impact"]["max_title_chars"] = 200
        self.p["advanced"]["publications"]["max_title_chars"] = 100
        s = fixture(self.p)
        s["sections"]["notable"][0]["title"] = "A" * 150
        cp.validate_snapshot(self.p, rehash(s), NOW)
        s["sections"]["latest"][0]["title"] = "A" * 150
        with self.assertRaisesRegex(fc.CollectionError, "invalid public display text"):
            cp.validate_snapshot(self.p, rehash(s), NOW)
        s = fixture(self.p)
        s["sections"]["notable"][0]["title"] = "A" * 201
        with self.assertRaisesRegex(fc.CollectionError, "invalid public display text"):
            cp.validate_snapshot(self.p, rehash(s), NOW)

    def test_upstream_fix_must_be_same_repository(self):
        bad = deepcopy(self.s)
        bad["sections"]["notable"][0]["fix_url"] = "https://github.com/another/project/pull/30"
        with self.assertRaisesRegex(fc.CollectionError, "invalid upstream fix link"):
            cp.validate_snapshot(self.p, rehash(bad), NOW)

    def test_previous_only_for_fresh_compatible_selection(self):
        self.assertEqual(cp.previous_selection(self.p, self.s, NOW), self.s["selection"])
        self.assertIsNone(cp.previous_selection(self.p, self.s, NOW + timedelta(days=8)))
        changed = deepcopy(self.p)
        changed["focus"]["daily_cap"] += 1
        self.assertIsNone(cp.previous_selection(changed, self.s, NOW))
        with self.assertRaisesRegex(fc.CollectionError, "too old"):
            cp.render(self.p, self.s, NOW + timedelta(hours=25), self.template)

    def test_empty_sections_without_invented_items(self):
        empty = deepcopy(self.s)
        empty["sections"] = {k: [] for k in cp.SECTIONS}
        empty["selection"]["selected"] = []
        html = cp.render(self.p, rehash(empty), NOW, self.template)
        self.assertEqual(html.count("No qualifying public items"), 4)

    def test_template_missing_or_duplicate_marker_fails(self):
        for t in (self.template.replace("<!-- CURATION:FOCUS -->", ""),
                  self.template + "<!-- CURATION:FOCUS -->"):
            with self.assertRaisesRegex(fc.CollectionError, "template marker"):
                cp.render(self.p, self.s, NOW, t)

    def test_build_stages_only_four_public_files(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "preview"
            with patch.object(cp, "collect", return_value=(self.s, {"fixture": True})):
                cp.build(self.p, None, None, NOW, target)
            self.assertEqual({x.name for x in (target / "public").iterdir()}, set(vs.PUBLIC))
            self.assertEqual({x.name for x in target.iterdir()}, {"public", "snapshot.json", "coverage.json"})
            self.assertEqual((target / "public" / "index.html").read_text(encoding="utf-8"),
                             cp.render(self.p, self.s, NOW, self.template))
            with self.assertRaisesRegex(fc.CollectionError, "already exists"):
                cp.build(self.p, None, None, NOW, target)

    def test_failed_collection_never_creates_preview(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "preview"
            with patch.object(cp, "collect", side_effect=fc.CollectionError("source unavailable")):
                with self.assertRaises(fc.CollectionError):
                    cp.build(self.p, None, None, NOW, target)
            self.assertFalse(target.exists())
            self.assertEqual(list(Path(root).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
