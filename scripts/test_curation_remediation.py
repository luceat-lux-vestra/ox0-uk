"""Independent remediation tests for live source gaps."""
from email.message import Message
from datetime import datetime, timezone
import unittest

import advanced_curation as ac
import focus_curation as fc
import marketplace as mp


class RateLimitTest(unittest.TestCase):
    def setUp(self):
        self.limits = fc.policy_load()["collection"]

    def error(self, status, **values):
        headers = Message()
        for key, value in values.items():
            headers[key.replace("_", "-")] = str(value)
        return fc.GitHubHTTPError(status, "/repos/example/product", headers)

    def test_primary_wait_respects_reset(self):
        err = self.error(403, X_RateLimit_Remaining=0, X_RateLimit_Reset=1030,
                         X_RateLimit_Resource="core")
        self.assertEqual(err.category, "primary_rate_limit")
        self.assertEqual(err.delay(self.limits, 1000, 0), 31)
        self.assertIsNone(err.delay(self.limits, 900, 0))
        self.assertIn("remaining=0", str(err))

    def test_secondary_wait_and_unknown_403(self):
        err = self.error(403, Retry_After=70)
        self.assertEqual(err.category, "secondary_or_throttled")
        self.assertEqual(err.delay(self.limits, 1000, 0), 70)
        self.assertEqual(self.error(429).delay(self.limits, 1000, 0), 60)
        denied = self.error(403, X_RateLimit_Remaining=12)
        self.assertEqual(denied.category, "forbidden_unknown")
        self.assertIsNone(denied.delay(self.limits, 1000, 0))

    def test_does_not_retry_inaccessible_repository(self):
        err = self.error(404)
        self.assertEqual(err.category, "not_found_or_inaccessible")
        self.assertIsNone(err.delay(self.limits, 1000, 0))


class PublicMetadataTest(unittest.TestCase):
    class API:
        def __init__(self, private=False, visibility="public"):
            self.private, self.visibility = private, visibility
            self.calls = []

        def get(self, path, **kwargs):
            self.calls.append((path, kwargs))
            return {"id": 100, "full_name": "example/product", "private": self.private,
                    "visibility": self.visibility, "fork": False, "archived": False}

    def test_public_flags_and_identity_required(self):
        api = self.API()
        self.assertEqual(ac.repo_meta(api, "example/product", 100)["id"], 100)
        self.assertEqual(api.calls, [("/repos/example/product", {})])
        with self.assertRaises(fc.VisibilityError):
            ac.repo_meta(self.API(private=True, visibility="private"), "example/product", 100)
        with self.assertRaises(fc.VisibilityError):
            ac.repo_meta(self.API(visibility="internal"), "example/product", 100)
        with self.assertRaisesRegex(fc.CollectionError, "ID changed"):
            ac.repo_meta(api, "example/product", 200)


class MarketplaceTest(unittest.TestCase):
    GROUP = "com.jetbrains.plugins"
    ID = "com.example.plugin"
    XML = b"""<metadata><groupId>com.jetbrains.plugins</groupId>
      <artifactId>com.example.plugin</artifactId><versioning>
      <release>1.2.3</release><versions><version>1.1</version>
      <version>1.2.3</version></versions></versioning></metadata>"""

    def test_stable_release_identity(self):
        self.assertEqual(mp.stable_version(self.XML, self.GROUP, self.ID, 4096), "1.2.3")

    def test_identity_and_release_must_match(self):
        for data in (self.XML.replace(b"com.example.plugin", b"other.plugin"),
                     self.XML.replace(b"<release>1.2.3", b"<release>9.9"),
                     self.XML.replace(b"1.2.3", b"1.2.3-SNAPSHOT")):
            with self.subTest(data=data):
                with self.assertRaises(fc.CollectionError):
                    mp.stable_version(data, self.GROUP, self.ID, 4096)

    def test_xml_boundary(self):
        with self.assertRaisesRegex(fc.CollectionError, "unsafe Marketplace XML"):
            mp.stable_version(b'<!DOCTYPE metadata [<!ENTITY x SYSTEM "file:///tmp/x">]>'
                              + self.XML, self.GROUP, self.ID, 4096)
        with self.assertRaisesRegex(fc.CollectionError, "invalid Marketplace metadata"):
            mp.stable_version(self.XML, self.GROUP, self.ID, 10)

    def test_default_stable_channel_endpoint(self):
        p = ac.load()
        class Client:
            def get(self, url, host, limit, accept):
                if url != ("https://plugins.jetbrains.com/maven/com/jetbrains/plugins/"
                           "com.example.plugin/maven-metadata.xml") or host != "plugins.jetbrains.com":
                    raise AssertionError("unexpected Marketplace endpoint")
                return MarketplaceTest.XML
        result = mp.collect_marketplace(Client(), p, self.ID)
        self.assertEqual(result["version"], "1.2.3")
        self.assertEqual(result["channel"], "JetBrains Marketplace")


if __name__ == "__main__":
    unittest.main()
