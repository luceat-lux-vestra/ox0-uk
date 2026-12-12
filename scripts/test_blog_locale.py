"""Locale catalogue tests: public metadata is not publication authorization."""
import base64
import json
import unittest
from unittest.mock import patch

from curation_test_fixtures import publication_sources
import advanced_curation as ac
import publication_source as publications
import blog_locale as bl
import curation_core as core
from test_advanced_curation import NOW


class ManifestAPI:
    def __init__(self, policy, source):
        c = source["locale_catalogue"]
        root = "/repos/" + policy["owner"] + "/" + c["repo"]
        self.commit_path = root + "/commits/main"
        self.directory_path = root + "/contents/" + c["directory"]
        self.manifest_path = self.directory_path + "/article/" + c["manifest"]
        self.calls = []
        self.variants = [{"slug": "english", "locale": "en"},
                         {"slug": "korean", "locale": "ko-KR"}]

    def get(self, path, **query):
        self.calls.append((path, query))
        if path == self.commit_path:
            return {"sha": "a" * 40}
        if path == self.directory_path:
            return [{"type": "dir", "name": "article"}]
        if path == self.manifest_path:
            return {"encoding": "base64", "content": base64.b64encode(
                json.dumps({"variants": self.variants, "body": "not projected"}).encode()
            ).decode()}
        raise AssertionError(path)


class LocaleTest(unittest.TestCase):
    def setUp(self):
        self.p = ac.load()
        self.source = next(row for row in publication_sources()
                           if row["host"] == "blog.ox0.uk")
        self.api = ManifestAPI(self.p, self.source)
        self.checked = []

    def metadata(self, api, repo, identity):
        self.checked.append((repo, identity))
        return {"fork": False, "archived": False, "default_branch": "main"}

    def test_catalogue_listing_at_cap_rejected(self):
        self.source["locale_catalogue"]["max_entries"] = 1
        with self.assertRaisesRegex(core.CollectionError, "listing unavailable or capped"):
            bl.collect_locales(self.api, self.p, self.source, self.metadata)

    def test_pinned_locale_projection(self):
        rows = bl.collect_locales(self.api, self.p, self.source, self.metadata)
        self.assertEqual(rows, {"english": "en", "korean": "ko-KR"})
        catalogue = self.source["locale_catalogue"]
        expected = (self.p["owner"] + "/" + catalogue["repo"], catalogue["id"])
        self.assertEqual(self.checked, [expected, expected])
        for path, query in self.api.calls[1:]:
            self.assertEqual(query, {"ref": "a" * 40})

    def test_duplicate_slug_is_error(self):
        self.api.variants.append({"slug": "english", "locale": "ko-KR"})
        with self.assertRaisesRegex(core.CollectionError, "duplicate Blog locale"):
            bl.collect_locales(self.api, self.p, self.source, self.metadata)

    def test_malformed_manifest_is_collection_failure(self):
        original = self.api.get
        depth = core.MAX_JSON_DEPTH + 1
        nested = b'{"variants":[{"slug":"english","locale":"en"}],"unused":' + b"[" * depth + b"0" + b"]" * depth + b"}"
        for payload in ("%%%", base64.b64encode(b"\xff").decode(),
                        base64.b64encode(nested).decode(),
                        base64.b64encode(b"{broken").decode(),
                        base64.b64encode(b"[]").decode(),
                        base64.b64encode(b'{"variants":[null]}').decode()):
            def get(path, **query):
                if path == self.api.manifest_path:
                    return {"encoding": "base64", "content": payload}
                return original(path, **query)
            with self.subTest(payload_length=len(payload)), patch.object(self.api, "get", side_effect=get):
                with self.assertRaises(core.CollectionError):
                    bl.collect_locales(self.api, self.p, self.source, self.metadata)

    def test_malformed_api_shapes_fail_as_collection_error(self):
        original = self.api.get
        for path_part, payload in ((self.api.commit_path, []), (self.api.directory_path, [None]),
                                   (self.api.manifest_path, []), (self.api.manifest_path, None)):
            def get(path, **query):
                if path == path_part:
                    return payload
                return original(path, **query)
            with self.subTest(path_part=path_part, payload=payload), patch.object(self.api, "get", side_effect=get):
                with self.assertRaises(core.CollectionError):
                    bl.collect_locales(self.api, self.p, self.source, self.metadata)

    def test_publication_requires_locale_and_rss_intersection(self):
        self.p["advanced"]["publications"].update(max_items_per_feed=3, max_feed_bytes=4096,
                                                  max_title_chars=240, max_origin_seconds=120)
        self.p["advanced"]["publications"]["sources"] = [self.source]
        expected_feed = "https://" + self.source["host"] + self.source["path"]
        class Feed:
            def get(self, url, host, limit, accept):
                if url != expected_feed:
                    raise AssertionError("unexpected page request")
                return b"""<rss><channel>
                    <item><title>English article</title><link>https://blog.ox0.uk/english/</link>
                    <pubDate>Wed, 09 Dec 2026 10:00:00 GMT</pubDate></item>
                    <item><title>English title Korean body</title><link>https://blog.ox0.uk/korean/</link>
                    <pubDate>Wed, 09 Dec 2026 10:00:00 GMT</pubDate></item>
                    <item><title>RSS only</title><link>https://blog.ox0.uk/rss-only/</link>
                    <pubDate>Wed, 09 Dec 2026 10:00:00 GMT</pubDate></item>
                    </channel></rss>"""
        with patch.object(publications, "collect_locales", return_value={"english": "en",
                          "korean": "ko-KR", "unpublished": "en"}), \
             patch.object(publications, "verify_publication", side_effect=lambda client, row, source, cfg, now:
                          ({**row, "published": row["feed_date"]}, None)) as verify:
            rows, coverage = publications.collect_latest(Feed(), self.p, NOW, self.api)
        self.assertEqual([x["url"] for x in rows], ["https://blog.ox0.uk/english/"])
        self.assertEqual(verify.call_count, 1)
        self.assertEqual(coverage[self.source["name"]]["rejections"], {"english_manifest_not_confirmed": 2})


if __name__ == "__main__":
    unittest.main()
