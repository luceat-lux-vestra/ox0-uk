"""Offline section isolation, trust boundary, and degraded publication tests."""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import contribution_source as contributions
import portfolio_source as portfolio
import publication_source as publications
import repository_source as repositories
import curation_preview as cp
import curation_publish as pub
import curation_core as core
import github_source as gh
import curation_rank as ranking
import focus_curation as fc
from test_curation_preview import fixture, NOW, snapshot_test_policy

real_collect_impact = contributions.collect_impact
real_collect_latest = publications.collect_latest
real_latest_cards = cp.latest_cards


class IsolationTest(unittest.TestCase):
    def setUp(self):
        self.p = snapshot_test_policy()
        self.s = fixture(self.p)
        self.cards = self.s["sections"]
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        def mock(module, name, **kwargs):
            return self.stack.enter_context(patch.object(module, name, **kwargs))
        self.focus_report = {str(row["id"]): {"eligible": True, "default_branch": "main"}
                             for row in self.p["projects"] if row["focus"]}
        self.focus = mock(fc, "collect", return_value=(set(), [], self.focus_report))
        mock(ranking, "focus_rank", return_value=[])
        mock(ranking, "focus_select", return_value=self.s["selection"])
        mock(cp, "focus_cards", return_value=self.cards["focus"])
        self.featured = mock(portfolio, "collect_featured", return_value=[])
        mock(cp, "featured_cards", return_value=self.cards["featured"])
        self.latest = mock(publications, "collect_latest", return_value=([], {}))
        mock(cp, "latest_cards", return_value=self.cards["latest"])
        self.notable = mock(contributions, "collect_impact", return_value=([], {}))
        mock(cp, "notable_cards", return_value=self.cards["notable"])
        self.real_metadata = fc.metadata
        self.meta = mock(fc, "metadata", return_value=(True, "main"))

    def collect(self):
        return cp.collect(self.p, None, None, NOW, isolate=True)[0]

    def test_marketplace_failure_preserves_focus_and_other_sections(self):
        self.featured.side_effect = core.CollectionError("Marketplace down")
        s = self.collect()
        self.assertEqual(s["unavailable"], ["featured"])
        self.assertEqual(s["sections"]["focus"], self.cards["focus"])
        self.assertEqual(s["sections"]["notable"], self.cards["notable"])
        self.meta.assert_called()
        self.assertEqual(s["sections"]["featured"], [])

    def test_focus_failure_removes_tie_breaker_and_challenge(self):
        self.focus.side_effect = core.CollectionError("search unavailable")
        s = self.collect()
        self.assertEqual(s["unavailable"], ["focus"])
        self.assertEqual(s["selection"]["selected"], [])
        self.assertIsNone(s["selection"]["challenge"])
        self.assertEqual(self.featured.call_args.args[3], [])
        self.assertEqual(s["sections"]["featured"], self.cards["featured"])

    def test_failed_focus_discards_release_observations_before_featured(self):
        def focus(api, p, now, evidence):
            with patch.object(evidence, "clear", wraps=evidence.clear) as clear:
                self.release_clear = clear
                # The same evidence instance reaches Featured, but is cleared
                # by the section boundary after this failed observation.
                self.release_evidence = evidence
            evidence.clear = self.release_clear
            raise core.CollectionError("incomplete Focus")
        def featured(*args):
            self.release_clear.assert_called_once_with()
            return []
        self.focus.side_effect = focus
        self.featured.side_effect = featured
        s = self.collect()
        self.assertEqual(s["unavailable"], ["focus"])
        self.assertIs(self.featured.call_args.args[5], self.release_evidence)
        self.release_clear.assert_called_once_with()

    def test_rss_parse_failure_does_not_hide_projects_or_upstream(self):
        self.latest.side_effect = ET.ParseError("invalid feed")
        s = self.collect()
        self.assertEqual(s["unavailable"], ["latest"])
        html = cp.render(self.p, s, NOW, cp.TEMPLATE.read_text(encoding="utf-8"))
        self.assertEqual(html.count("Automatic updates are temporarily unavailable."), 1)
        self.assertIn("Verified upstream fix", html)
        self.assertNotIn("Rust &amp; reliability", html)
        self.assertIsNone(cp.previous_selection(self.p, s, NOW))

    def test_malformed_utf8_source_uses_real_adapter_and_isolated_boundary(self):
        cfg = self.p["advanced"]["publications"]
        source = next(row for row in cfg["sources"] if row["host"] == "ek.ox0.uk")
        class Client:
            def get(self, *args):
                return b"\xff"
        client = Client()
        row = {"url": "https://ek.ox0.uk/test"}
        for parser in (
            lambda: publications.parse_feed(b"\xff", source, cfg, NOW),
            lambda: publications.parse_sitemap(b"\xff", source["host"], cfg),
            lambda: publications.verify_publication(client, row, source, cfg, NOW),
        ):
            with self.subTest(parser=parser):
                self.latest.side_effect = lambda *args: parser()
                s = self.collect()
                self.assertEqual(s["unavailable"], ["latest"])
                self.assertEqual(s["sections"]["focus"], self.cards["focus"])
                self.assertEqual(s["sections"]["featured"], self.cards["featured"])
                self.assertEqual(s["sections"]["notable"], self.cards["notable"])
                with self.assertRaisesRegex(core.CollectionError, "invalid public source encoding"):
                    cp.collect(self.p, None, None, NOW)

    def test_real_partial_publication_source_discards_incomplete_origin(self):
        self.p["advanced"]["publications"].update(max_items_per_feed=2, max_feed_bytes=4096,
                                                  max_page_bytes=4096, max_origin_seconds=120)
        sources = {row["host"]: row for row in self.p["advanced"]["publications"]["sources"]}
        for host, source in sources.items():
            source["date_authority"] = "feed" if host == "blog.ox0.uk" else "page_or_feed_order"
        names = {host: row["name"] for host, row in sources.items()}
        feeds = {"https://" + host + row["path"] for host, row in sources.items()}
        sitemaps = {"https://" + host + row["sitemap_path"] for host, row in sources.items()
                    if "sitemap_path" in row}

        class Client:
            def get(self, url, host, limit, accept):
                if url in feeds:
                    links = ["first", "second"] if host == "ek.ox0.uk" else ["first"]
                    items = "".join(
                        f"<item><title>Public article {slug}</title><link>https://{host}/{slug}/</link>"
                        "<pubDate>Wed, 09 Dec 2026 10:00:00 GMT</pubDate></item>" for slug in links)
                    return ("<rss><channel>" + items + "</channel></rss>").encode()
                if url in sitemaps:
                    return b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"/>'
                if url == "https://ek.ox0.uk/second/":
                    raise core.CollectionError("page outage")
                return f'<html lang="en"><head><link rel="canonical" href="{url}"></head></html>'.encode()

        self.latest.side_effect = lambda *args, **kwargs: real_collect_latest(
            Client(), self.p, NOW, None, *args[4:], **kwargs)
        cp.latest_cards.side_effect = real_latest_cards
        with patch.object(publications, "collect_locales", return_value={"first": "en"}):
            result, coverage = cp.collect(self.p, None, None, NOW, isolate=True)
            self.assertEqual(result["partial_latest"], [names["ek.ox0.uk"]])
            self.assertNotIn("unavailable", result)
            self.assertEqual({row["source"] for row in result["sections"]["latest"]},
                             {names["r2a.ox0.uk"], names["blog.ox0.uk"]})
            self.assertEqual(coverage["latest"][names["ek.ox0.uk"]]["status"], "unavailable")
            self.assertEqual(coverage["latest"][names["r2a.ox0.uk"]]["status"], "complete")
            self.assertIsNone(cp.previous_selection(self.p, result, NOW))
            html = cp.render(self.p, result, NOW, cp.TEMPLATE.read_text(encoding="utf-8"))
            self.assertIn("Updates temporarily unavailable: " + cp.e(names["ek.ox0.uk"]) + ".", html)
            self.assertNotIn('href="https://ek.ox0.uk/first/"', html)
            with self.assertRaisesRegex(core.CollectionError, "page outage"):
                cp.collect(self.p, None, None, NOW)

            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state = root / "state.json"
                state.write_text("previous observation")
                with patch.object(pub, "live_matches", return_value=False):
                    decision = pub.refresh(self.p, None, None, NOW, root / "preview", state)
                self.assertEqual(decision["mode"], "degraded")
                self.assertFalse(decision["fresh"])
                self.assertTrue(decision["deploy"])
                self.assertEqual(state.read_text(), "previous observation")

    def test_non_ascii_unavailable_origin_keeps_healthy_sections(self):
        import io
        import sys
        source = next(row for row in self.p["advanced"]["publications"]["sources"]
                      if row["host"] == "ek.ox0.uk")
        source["name"] = "Caf\u00e9"
        self.cards["latest"] = [self.cards["latest"][1]]
        cp.latest_cards.return_value = self.cards["latest"]
        names = [row["name"] for row in self.p["advanced"]["publications"]["sources"]]
        self.latest.return_value = ([], {name: {"status": "unavailable" if name == source["name"] else "complete"}
                                         for name in names})
        stream = io.BytesIO()
        with io.TextIOWrapper(stream, encoding="ascii") as stdout, patch.object(sys, "stdout", stdout):
            result = self.collect()
            stdout.flush()
            self.assertIn(b"CURATION_PUBLICATION_SOURCE_UNAVAILABLE=Caf\\xe9", stream.getvalue())
        self.assertEqual(result["partial_latest"], [source["name"]])
        self.assertNotIn("unavailable", result)
        for section in ("focus", "featured", "notable", "latest"):
            self.assertEqual(result["sections"][section], self.cards[section])
        html = cp.render(self.p, result, NOW, cp.TEMPLATE.read_text(encoding="utf-8"))
        self.assertIn("Updates temporarily unavailable: Caf\u00e9.", html)

    def test_partial_latest_status_is_validated_and_digest_bound(self):
        self.cards["latest"] = [self.cards["latest"][1]]
        cp.latest_cards.return_value = self.cards["latest"]
        names = {row["host"]: row["name"] for row in self.p["advanced"]["publications"]["sources"]}
        knowledge, writing = names["ek.ox0.uk"], names["blog.ox0.uk"]
        self.latest.return_value = ([], {name: {"status": "unavailable" if name == knowledge else "complete"}
                                         for name in names.values()})
        s = self.collect()
        self.assertEqual(s["partial_latest"], [knowledge])
        unknown = "Unconfigured fixture source"
        while unknown in names.values():
            unknown += "X"
        for partial in ([writing], [unknown], [knowledge, knowledge],
                        list(names.values()), []):
            with self.subTest(partial=partial):
                bad = deepcopy(s)
                bad["partial_latest"] = partial
                bad["content_sha256"] = cp.content_digest(bad["sections"], (), partial)
                with self.assertRaises(core.CollectionError):
                    cp.validate_snapshot(self.p, bad, NOW)
        bad = deepcopy(s)
        bad.pop("partial_latest")
        with self.assertRaisesRegex(core.CollectionError, "snapshot content digest mismatch"):
            cp.validate_snapshot(self.p, bad, NOW)

    def test_all_publication_origins_failed_preserves_visibility_error(self):
        for failure in (core.CollectionError("outage"), core.VisibilityError("revoked")):
            with self.subTest(failure=type(failure)), patch.object(
                    publications, "collect_publication_source", side_effect=failure):
                with self.assertRaises(type(failure)) as raised:
                    real_collect_latest(None, self.p, NOW, isolate=True)
                self.assertIs(type(raised.exception), type(failure))

    def test_real_repository_identity_failure_suppresses_both_project_sections(self):
        class API:
            def get(self, path):
                return {"id": 123, "full_name": "example/product"}
        self.featured.side_effect = lambda *args: repositories.repo_meta(API(), "example/product", 456)
        s = self.collect()
        self.assertEqual(s["unavailable"], ["focus", "featured"])
        self.assertEqual(s["sections"]["latest"], self.cards["latest"])
        self.meta.assert_not_called()

    def test_repository_404_suppresses_projects_but_other_http_failure_isolated(self):
        class API:
            def __init__(self, status):
                self.status = status
            def get(self, path):
                raise gh.GitHubHTTPError(self.status, path, {})
        for status, unavailable in ((404, ["focus", "featured"]), (503, ["featured"])):
            with self.subTest(status=status):
                self.featured.side_effect = lambda *args: repositories.repo_meta(API(status), "example/product")
                snapshot = self.collect()
                self.assertEqual(snapshot["unavailable"], unavailable)
                self.assertEqual(snapshot["sections"]["latest"], self.cards["latest"])
                self.assertEqual(snapshot["sections"]["notable"], self.cards["notable"])

    def test_focus_metadata_404_suppresses_both_sections(self):
        class API:
            def __init__(self, status):
                self.status = status
            def get(self, path):
                raise gh.GitHubHTTPError(self.status, path, {})
        row = next(row for row in self.p["projects"] if row["focus"])
        for status, unavailable in ((404, ["focus", "featured"]), (503, ["focus"])):
            with self.subTest(status=status):
                self.focus.side_effect = lambda *args: self.real_metadata(API(status), self.p, row)
                self.assertEqual(self.collect()["unavailable"], unavailable)

    def test_shared_project_visibility_failure_suppresses_both_project_sections(self):
        self.featured.side_effect = core.VisibilityError("revoked")
        s = self.collect()
        self.assertEqual(s["unavailable"], ["focus", "featured"])
        self.assertEqual(s["selection"]["selected"], [])
        self.assertEqual(s["sections"]["latest"], self.cards["latest"])

    def test_ambiguous_failure_requires_fresh_selected_project_metadata(self):
        self.featured.side_effect = core.CollectionError("unavailable")
        self.meta.side_effect = core.CollectionError("unknown identity")
        s = self.collect()
        self.assertEqual(s["unavailable"], ["focus", "featured"])

    def test_final_project_gate_runs_on_success_in_both_modes(self):
        self.meta.side_effect = core.CollectionError("metadata unavailable")
        s = self.collect()
        self.assertEqual(s["unavailable"], ["focus", "featured"])
        self.assertEqual(s["sections"]["notable"], self.cards["notable"])
        with self.assertRaises(core.VisibilityError):
            cp.collect(self.p, None, None, NOW)
        self.meta.side_effect = None
        self.meta.return_value = (False, "main")
        self.assertEqual(self.collect()["unavailable"], ["focus", "featured"])
        with self.assertRaises(core.VisibilityError):
            cp.collect(self.p, None, None, NOW)
        self.meta.return_value = (True, "main")
        self.assertEqual(cp.collect(self.p, None, None, NOW)[0]["sections"], self.cards)

    def test_excluded_focus_support_must_remain_in_same_eligibility_state(self):
        family = self.s["selection"]["selected"][0]
        support = {"id": 987654321, "family": family, "role": "support",
                   "focus": True, "featured": False, "name": "support-fixture"}
        self.p["projects"].append(support)
        self.focus_report[str(support["id"])] = {"eligible": False, "default_branch": "main"}
        self.meta.side_effect = lambda api, p, row: (row["id"] != support["id"], "main")
        self.assertEqual(self.collect()["sections"], self.cards)
        self.meta.side_effect = lambda api, p, row: (True, "main")
        self.assertEqual(self.collect()["unavailable"], ["focus", "featured"])
        self.focus_report.pop(str(support["id"]))
        self.assertEqual(self.collect()["unavailable"], ["focus", "featured"])

    def test_real_malformed_blog_response_only_disables_latest(self):
        import blog_locale as bl
        from test_blog_locale import ManifestAPI
        source = next(row for row in self.p["advanced"]["publications"]["sources"]
                      if row["host"] == "blog.ox0.uk")
        api = ManifestAPI(self.p, source)
        original = api.get
        def get(path, **query):
            return [] if path == api.manifest_path else original(path, **query)
        api.get = get
        self.latest.side_effect = lambda *args: bl.collect_locales(
            api, self.p, source, lambda *args: {"fork": False, "archived": False, "default_branch": "main"})
        self.assertEqual(self.collect()["unavailable"], ["latest"])

    def test_real_malformed_notable_detail_isolated(self):
        owner = self.p["owner"]
        class API:
            def search(self, query):
                if "is:pr" in query:
                    return []
                return [{"id": 12, "number": 12, "repository_url": gh.API + "/repos/upstream/product",
                         "user": {"login": owner}, "state": "closed", "closed_at": NOW.isoformat()}]

            def get(self, path):
                if path == "/repos/upstream/product":
                    return {"id": 123, "full_name": "upstream/product", "private": False,
                            "visibility": "public", "fork": False, "archived": False}
                if path == "/repos/upstream/product/issues/12":
                    return []
                raise AssertionError(path)

        self.notable.side_effect = lambda *args: real_collect_impact(API(), self.p, NOW)
        result = self.collect()
        self.assertEqual(result["unavailable"], ["notable"])
        for name in ("focus", "featured", "latest"):
            self.assertEqual(result["sections"][name], self.cards[name])
        with self.assertRaisesRegex(core.CollectionError, "invalid GitHub object response"):
            cp.collect(self.p, None, None, NOW)

    def test_external_data_exceptions_stay_inside_each_section(self):
        for name, collector in (("focus", self.focus), ("featured", self.featured),
                                ("latest", self.latest), ("notable", self.notable)):
            for error in core.DATA_ERRORS:
                with self.subTest(name=name, error=error):
                    collector.side_effect = error("malformed source")
                    result = self.collect()
                    self.assertEqual(result["unavailable"], [name])
                    for other in cp.SECTIONS:
                        self.assertEqual(result["sections"][other],
                                         [] if other == name else self.cards[other])
                    with self.assertRaises(error):
                        cp.collect(self.p, None, None, NOW)
                    collector.side_effect = None

    def test_projection_validated_before_section_completion(self):
        self.cards["latest"][0]["url"] = "https://ek.ox0.uk/notes/stats%2Eox0.uk"
        result = self.collect()
        self.assertEqual(result["unavailable"], ["latest"])
        self.assertEqual(result["sections"]["focus"], self.cards["focus"])
        self.assertEqual(result["sections"]["notable"], self.cards["notable"])
        html = cp.render(self.p, result, NOW, cp.TEMPLATE.read_text(encoding="utf-8"))
        self.assertNotIn("stats%2Eox0.uk", html)
        self.assertEqual(html.count("Automatic updates are temporarily unavailable."), 1)
        with self.assertRaisesRegex(core.CollectionError, "operations host in public card URL"):
            cp.collect(self.p, None, None, NOW)

    def test_disallowed_output_characters_are_isolated_before_render(self):
        for section, row in (("latest", self.cards["latest"][0]),
                             ("notable", self.cards["notable"][0])):
            original = row["title"]
            for suffix in ("\u3130", "\u1100", "\ud800"):
                with self.subTest(section=section, suffix=repr(suffix)):
                    row["title"] = original + suffix
                    result = self.collect()
                    self.assertEqual(result["unavailable"], [section])
                    for other in cp.SECTIONS:
                        self.assertEqual(result["sections"][other],
                                         [] if other == section else self.cards[other])
                    html = cp.render(self.p, result, NOW, cp.TEMPLATE.read_text(encoding="utf-8"))
                    self.assertEqual(html.count("Automatic updates are temporarily unavailable."), 1)
                    html.encode("utf-8")
                    with self.assertRaisesRegex(core.CollectionError, "invalid public display text"):
                        cp.collect(self.p, None, None, NOW)
            row["title"] = original

    def test_invalid_focus_projection_clears_tie_breaker_before_featured(self):
        self.cards["focus"][0]["completed"] = 0
        result = self.collect()
        self.assertEqual(result["unavailable"], ["focus"])
        self.assertEqual(result["selection"]["selected"], [])
        self.assertEqual(self.featured.call_args.args[3], [])
        self.assertEqual(result["sections"]["featured"], self.cards["featured"])

    def test_programmer_assertion_is_not_silently_degraded(self):
        self.latest.side_effect = AssertionError("internal invariant")
        with self.assertRaises(AssertionError):
            self.collect()

    def test_total_failure_retains_original_exception_boundary(self):
        for method in (self.focus, self.featured, self.latest, self.notable):
            method.side_effect = core.CollectionError("unavailable")
        with self.assertRaises(core.CollectionError) as ordinary:
            self.collect()
        self.assertIs(type(ordinary.exception), core.CollectionError)
        self.featured.side_effect = core.VisibilityError("revoked")
        with self.assertRaises(core.VisibilityError):
            self.collect()

    def test_strict_preview_does_not_allow_degraded_collection(self):
        self.latest.side_effect = core.CollectionError("unavailable")
        with self.assertRaises(core.CollectionError):
            cp.collect(self.p, None, None, NOW)

    def test_unavailable_section_cannot_contain_cards_even_with_new_digest(self):
        self.latest.side_effect = core.CollectionError("unavailable")
        s = self.collect()
        bad = deepcopy(s)
        bad["sections"]["latest"] = self.cards["latest"]
        bad["content_sha256"] = cp.content_digest(bad["sections"], bad["unavailable"])
        with self.assertRaises(core.CollectionError):
            cp.validate_snapshot(self.p, bad, NOW)

    def test_degraded_publication_preserves_cache_and_verifies_changed_bytes(self):
        self.latest.side_effect = core.CollectionError("unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state.json"
            state.write_text("previous observation")
            for matches in (False, True):
                with patch.object(pub, "live_matches", return_value=matches):
                    result = pub.refresh(self.p, None, None, NOW, root / str(matches), state)
                self.assertEqual(result["mode"], "degraded")
                self.assertEqual(result["deploy"], not matches)
                self.assertFalse(result["fresh"])
                self.assertEqual(state.read_text(), "previous observation")
                self.assertEqual(set(result["files"]), {"index.html", "styles.css", "robots.txt", "sitemap.xml"})


if __name__ == "__main__":
    unittest.main()
