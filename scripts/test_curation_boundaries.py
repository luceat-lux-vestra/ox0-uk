"""Regression tests for source boundaries found in the third full review."""
from datetime import timedelta
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import advanced_curation as ac
import curation_preview as cp
import focus_curation as fc
import marketplace as mp
from test_advanced_curation import FixAPI, NOW, PAST
from test_curation_preview import fixture
import test_curation_remediation as fixtures


class BoundaryTest(unittest.TestCase):
    def setUp(self):
        self.p = ac.load()

    def test_linear_container_prefix_scan(self):
        # Long non-matching input formerly triggered quadratic backtracking.
        # Avoid brittle wall-clock assertions: exercise the large real input
        # and many prefixes; the scanner advances monotonically by construction.
        whitespace = " " * 65536
        for line in (whitespace + "x", "> " * 32768 + "x",
                     "- " * 32768 + "ordinary text"):
            self.assertFalse(ac.container_fence(line))
        for line in (whitespace + "~~~", "> " * 32768 + "```", "- " * 32768 + "~~~"):
            self.assertTrue(ac.container_fence(line))
        self.assertEqual(ac.closing_prose(whitespace + "x\nFixes #12").splitlines()[-1],
                         "Fixes #12")

    def test_github_decoder_normalizes_nested_json(self):
        api = fc.GitHub(self.p)
        depth = fc.MAX_JSON_DEPTH + 1
        raw = b"[" * depth + b"0" + b"]" * depth
        response = BytesIO(raw)
        response.headers = Message()
        response.headers["Content-Length"] = str(len(raw))
        with patch.object(api.opener, "open", return_value=response), \
             self.assertRaisesRegex(fc.CollectionError, "invalid GitHub JSON"):
            api.get("/test")
        self.assertEqual(fc.decode_json(b'{"valid":[1,2]}', "fixture"), {"valid": [1, 2]})

    def test_json_depth_exact_boundary_and_predecoder_rejection(self):
        for opening, closing in (("[", "]"), ('{"x":', "}")):
            with self.subTest(opening=opening):
                boundary = opening * fc.MAX_JSON_DEPTH + "0" + closing * fc.MAX_JSON_DEPTH
                self.assertIsNotNone(fc.decode_json(boundary, "fixture"))
                beyond = opening + boundary + closing
                with patch.object(fc.json, "loads", side_effect=AssertionError("decoder must not run")) as decoder:
                    with self.assertRaisesRegex(fc.CollectionError, "invalid fixture JSON"):
                        fc.decode_json(beyond, "fixture")
                    decoder.assert_not_called()

    def test_json_depth_ignores_brackets_and_escaped_quotes_in_strings(self):
        value = {"nested": ['[{' * 200 + '\\"' + '}]' * 200,
                            "\\" * 3 + '"', "plain", "\u2603"]}
        encoded = json.dumps(value, ensure_ascii=False)
        self.assertEqual(fc.decode_json(encoded, "fixture"), value)
        self.assertEqual(fc.decode_json(encoded.encode("utf-8-sig"), "fixture"), value)
        self.assertEqual(fc.decode_json(encoded.encode("utf-8"), "fixture"), value)
        for bad in (b"\xff", encoded.encode("utf-16"), encoded.encode("utf-32"),
                    '{"x":[}', ']', '"unterminated', '["bad\\q"]'):
            with self.subTest(bad_type=type(bad)), self.assertRaisesRegex(fc.CollectionError, "invalid fixture JSON"):
                fc.decode_json(bad, "fixture")

    def test_json_decoder_recursion_exception_is_normalized_independently(self):
        with patch.object(fc.json, "loads", side_effect=RecursionError("private input")), \
             self.assertRaisesRegex(fc.CollectionError, "^invalid fixture JSON$"):
            fc.decode_json(b'{"valid":true}', "fixture")

    def test_utc_overflow_is_collection_error(self):
        for value in ("0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"):
            with self.assertRaisesRegex(fc.CollectionError, "invalid timestamp"):
                fc.utc(value)

    def test_search_budget_independent_of_file_budget(self):
        self.p["collection"].update(page_size=40, max_pages=20, max_pr_file_pages=75)
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "policy.json"
            path.write_text(json.dumps(self.p), encoding="utf-8")
            with self.assertRaisesRegex(fc.CollectionError, "search pagination budget"):
                fc.policy_load(path)
            self.p["collection"]["max_pages"] = 25
            path.write_text(json.dumps(self.p), encoding="utf-8")
            self.assertEqual(fc.policy_load(path)["collection"]["max_pages"], 25)

    def test_http_error_closed_before_retry(self):
        api = fc.GitHub(self.p)
        headers = Message()
        headers["Retry-After"] = "1"
        stream = BytesIO(b"not logged")
        error = HTTPError(fc.API + "/test", 429, "rate limited", headers, stream)
        def sleep(seconds):
            self.assertTrue(stream.closed)
        with patch.object(api.opener, "open", side_effect=[error, TimeoutError(), TimeoutError()]), \
             patch.object(fc.time, "sleep", side_effect=sleep), self.assertRaises(fc.CollectionError):
            api.get("/test")

    def test_focus_identity_mismatch_is_visibility_error(self):
        row = next(x for x in self.p["projects"] if x["focus"])
        data = {"id": row["id"], "full_name": self.p["owner"] + "/" + row["name"],
                "private": False, "visibility": "public", "fork": False,
                "archived": False, "default_branch": "main"}
        class API:
            def get(self, path):
                return data
        self.assertEqual(fc.metadata(API(), self.p, row), (True, "main"))
        for key, value in (("id", 1), ("full_name", None), ("full_name", "other/repo")):
            old = data[key]
            data[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(fc.VisibilityError):
                fc.metadata(API(), self.p, row)
            data[key] = old

    def test_comment_and_fence_order_and_tab_indentation(self):
        cfg = self.p["advanced"]["impact"]
        issue = {"number": 12, "state": "closed", "state_reason": "completed",
                 "created_at": "2025-01-01T00:00:00Z", "closed_at": PAST}
        for body in ("<!--\n~~~\n-->\nFixes #12", "~~~\n<!--\n~~~\nFixes #12",
                     "  Fixes #12", "Fixes #12 <!-- note -->"):
            with self.subTest(body=body):
                self.assertIsNotNone(ac.verified_fix(FixAPI(body), "upstream/product", issue, NOW, cfg))
        for body in ("\tFixes #12", " \tFixes #12", "<!--\nFixes #12\n-->", "~~~\nFixes #12"):
            with self.subTest(body=body):
                self.assertIsNone(ac.verified_fix(FixAPI(body), "upstream/product", issue, NOW, cfg))

    def test_nested_fences_cannot_prove_fix(self):
        cfg = self.p["advanced"]["impact"]
        issue = {"number": 12, "state": "closed", "state_reason": "completed",
                 "created_at": "2025-01-01T00:00:00Z", "closed_at": PAST}
        for body in ("- ~~~\n  Fixes #12\n  ~~~",
                     "1. ```\n   Fixes #12\n   ```",
                     "> ~~~\n> Fixes #12\n> ~~~",
                     "- item\n    ~~~\n  Fixes #12\n    ~~~"):
            with self.subTest(body=body):
                self.assertIsNone(ac.verified_fix(FixAPI(body), "upstream/product", issue, NOW, cfg))
        self.assertIsNotNone(ac.verified_fix(FixAPI("Fixes #12"), "upstream/product", issue, NOW, cfg))

    def test_inert_text_metadata_not_document_evidence(self):
        link = '<link rel="canonical" href="https://blog.ox0.uk/test/">'
        for tag in ("noscript", "title", "textarea", "xmp", "iframe", "noembed", "noframes"):
            for suffix in ("", "/"):
                with self.subTest(tag=tag, suffix=suffix):
                    parser = ac.PageMeta()
                    parser.feed('<html lang="en"><head><' + tag + suffix + '>' + link +
                                '</' + tag + '>' + link + '</head></html>')
                    parser.close()
                    self.assertEqual(parser.canonicals, ["https://blog.ox0.uk/test/"])
        parser = ac.PageMeta()
        parser.feed('<html lang="en"><plaintext>' + link)
        self.assertEqual(parser.canonicals, [])

    def test_schema_version_rejects_boolean_and_float(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "policy.json"
            for schema in (True, 1.0, False, "1"):
                path.write_text(json.dumps(dict(self.p, schema=schema)), encoding="utf-8")
                with self.subTest(schema=schema), self.assertRaisesRegex(fc.CollectionError, "unsupported policy"):
                    fc.policy_load(path)
            path.write_text(json.dumps(self.p), encoding="utf-8")
            self.assertEqual(fc.policy_load(path)["schema"], 1)

    def test_template_metadata_not_document_evidence(self):
        link = '<link rel="canonical" href="https://blog.ox0.uk/test/">'
        parser = ac.PageMeta()
        parser.feed('<html lang="en"><head><template><template>' + link +
                    '</template><meta property="og:url" content="https://blog.ox0.uk/test/"></template></head></html>')
        parser.close()
        self.assertEqual(parser.canonicals, [])
        self.assertEqual(parser.og_urls, [])
        parser = ac.PageMeta()
        parser.feed('<html lang="en"><head><template>' + link + '</template>' + link + '</head></html>')
        parser.close()
        self.assertEqual(parser.canonicals, ["https://blog.ox0.uk/test/"])

    def test_upstream_fix_merge_recency_not_only_closure(self):
        cfg = self.p["advanced"]["impact"]
        issue = {"number": 12, "state": "closed", "state_reason": "completed",
                 "created_at": "2025-01-01T00:00:00Z", "closed_at": NOW.isoformat()}
        for seconds, accepted in ((0, True), (-1, False)):
            api = FixAPI()
            raw = api.get("unused")
            raw["merged_at"] = (NOW - timedelta(days=cfg["recent_fix_days"]) +
                                timedelta(seconds=seconds)).isoformat()
            with patch.object(api, "get", return_value=raw):
                result = ac.verified_fix(api, "upstream/product", issue, NOW, cfg)
            self.assertEqual(result is not None, accepted)

    def test_marketplace_absence_preserves_other_evidence(self):
        calls = []
        class Client:
            def get(self, url, host, limit, accept):
                calls.append(url)
                data = [dict(fixtures.MarketplaceTest.UPDATE, channel="eap")] if "/updates?" in url else fixtures.MarketplaceTest.META
                return json.dumps(data).encode()
        self.assertIsNone(mp.collect_marketplace(Client(), self.p, fixtures.MarketplaceTest.ID, 123, NOW))
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], calls[-1])
        rows = [{"id": 1, "documented": True, "stable_release": True, "stars": 0, "marketplace": None},
                {"id": 2, "documented": True, "stable_release": True, "stars": 0, "marketplace": None}]
        self.assertEqual([x["id"] for x in ac.featured_rank(self.p, rows)], [1, 2])

    def test_preview_validates_staged_robots_and_sitemap_before_rename(self):
        s = fixture(self.p)
        for name, body in (("robots.txt", "Sitemap: https://wrong.example/sitemap.xml\n"),
                           ("sitemap.xml", '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://wrong.example/</loc></url></urlset>')):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as root:
                root = Path(root)
                source = root / "source"
                source.mkdir()
                for filename in ("robots.txt", "sitemap.xml", "styles.css"):
                    shutil.copyfile(cp.ROOT / filename, source / filename)
                (source / name).write_text(body, encoding="utf-8")
                target = root / "preview"
                with patch.object(cp, "ROOT", source), patch.object(cp, "collect", return_value=(s, {})), \
                     self.assertRaises(SystemExit):
                    cp.build(self.p, None, None, NOW, target)
                self.assertFalse(target.exists())
                self.assertEqual(list(root.glob(".curation-*")), [])


if __name__ == "__main__":
    unittest.main()
