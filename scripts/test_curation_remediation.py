"""Independent remediation tests for live source gaps."""
from email.message import Message
from datetime import datetime, timezone
import unittest
from unittest.mock import patch, MagicMock
import json
from test_curation_review import response

import advanced_curation as ac
import public_source as publics
import repository_source as repositories
import curation_core as core
import github_source as gh
import marketplace as mp


class RateLimitTest(unittest.TestCase):
    def setUp(self):
        self.limits = dict(core.policy_load()["collection"], max_rate_wait_seconds=120,
                           secondary_backoff_seconds=60)

    def error(self, status, **values):
        headers = Message()
        for key, value in values.items():
            headers[key.replace("_", "-")] = str(value)
        return gh.GitHubHTTPError(status, "/repos/example/product", headers)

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
        self.assertEqual(repositories.repo_meta(api, "example/product", 100)["id"], 100)
        self.assertEqual(api.calls, [("/repos/example/product", {})])
        with self.assertRaises(core.VisibilityError):
            repositories.repo_meta(self.API(private=True, visibility="private"), "example/product", 100)
        with self.assertRaises(core.VisibilityError):
            repositories.repo_meta(self.API(visibility="internal"), "example/product", 100)
        with self.assertRaisesRegex(core.VisibilityError, "ID changed"):
            repositories.repo_meta(api, "example/product", 200)

    def test_malformed_repository_identity_is_visibility_failure(self):
        valid = self.API().get("/repos/example/product")
        for data in (None, [], {}, dict(valid, full_name=None),
                     dict(valid, full_name="example/other"), dict(valid, id=True)):
            api = self.API()
            api.get = lambda path: data
            with self.subTest(data=data), self.assertRaisesRegex(core.VisibilityError, "repository identity mismatch"):
                repositories.repo_meta(api, "example/product", 100)


class MarketplaceTest(unittest.TestCase):
    ID = "com.example.plugin"
    NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)
    META = {"id": 123, "xmlId": ID, "isHidden": False, "isBlocked": False,
            "approve": False, "downloads": 278}
    UPDATE = {"id": 456, "channel": "", "approve": True, "listed": True,
              "hidden": False, "version": "1.2.3", "cdate": "1795231656000"}

    def setUp(self):
        self.policy = ac.load()
        self.cfg = self.policy["advanced"]["portfolio"]["marketplace"]

    def test_metadata_identity_and_visibility(self):
        self.assertEqual(mp.project_metadata(self.META, self.ID, 123), 278)
        with self.assertRaises(core.CollectionError):
            mp.project_metadata(self.META, self.ID, 321)
        for flag in ("isHidden", "isBlocked"):
            with self.assertRaises(core.VisibilityError):
                mp.project_metadata(dict(self.META, **{flag: True}), self.ID, 123)
        self.assertIsNone(mp.project_metadata(dict(self.META, downloads=None), self.ID, 123))

    def test_stable_update_approval_and_channel(self):
        self.assertEqual(mp.stable_update([self.UPDATE], self.cfg, self.NOW)[2], "1.2.3")
        for key, value in (("approve", False), ("listed", False), ("hidden", True),
                           ("channel", "eap")):
            with self.subTest(key=key):
                self.assertIsNone(mp.stable_update([dict(self.UPDATE, **{key: value})], self.cfg, self.NOW))
        self.assertIsNone(mp.stable_update([], self.cfg, self.NOW))
        for key, value in (("version", "1.0-SNAPSHOT"), ("approve", None), ("channel", None)):
            with self.subTest(key=key), self.assertRaises(core.CollectionError):
                mp.stable_update([dict(self.UPDATE, **{key: value})], self.cfg, self.NOW)
        with self.assertRaises(core.CollectionError):
            mp.stable_update([self.UPDATE, self.UPDATE], self.cfg, self.NOW)

    def test_invalid_marketplace_payload_is_collection_failure(self):
        class Client:
            def get(self, *args):
                return self.raw
        client = Client()
        depth = core.MAX_JSON_DEPTH + 1
        nested = b'{"unused":' + b"[" * depth + b"0" + b"]" * depth + b"}"
        for raw in (b"\xff", b"{broken", nested):
            client.raw = raw
            with self.subTest(payload_length=len(raw)), self.assertRaisesRegex(core.CollectionError, "invalid Marketplace JSON"):
                mp.read_json(client, "https://plugins.jetbrains.com/api/plugins/123", self.cfg)

    def test_update_query_boundary(self):
        size = self.cfg["updates_page_size"]
        url = f"https://plugins.jetbrains.com/api/plugins/123/updates?channel=&size={size}"
        self.assertTrue(mp.update_url_allowed(url, self.cfg))
        for bad in (url + "&other=1", url + "#x", url.replace("123", "../123"),
                    url.replace("https:", "http:"), url.replace(f"size={size}", f"size={size + 1}")):
            self.assertFalse(mp.update_url_allowed(bad, self.cfg))

    def test_public_plugin_and_updates_identity(self):
        calls = []
        updates = f'https://plugins.jetbrains.com/api/plugins/123/updates?channel=&size={self.cfg["updates_page_size"]}'
        client = publics.FeedClient(self.policy)

        def open_response(request, **kwargs):
            url = request.full_url
            calls.append(url)
            if url == "https://plugins.jetbrains.com/api/plugins/intellij/com.example.plugin":
                data = self.META
            elif url == updates:
                data = [self.UPDATE]
            else:
                raise AssertionError("unexpected Marketplace endpoint")
            return response(data=json.dumps(data).encode("utf-8"), url=url)

        opener = MagicMock()
        opener.open.side_effect = open_response

        def worker(command, timeout, limit):
            url, host, _, accept, _ = command[-5:]
            return publics.request_public(opener, url, host, limit, accept, timeout)

        with patch.object(publics, "run_public_worker", side_effect=worker):
            result = mp.collect_marketplace(client, self.policy, self.ID, 123, self.NOW)
        self.assertEqual(result["version"], "1.2.3")
        self.assertEqual(result["downloads"], 278)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], calls[2])

if __name__ == "__main__":
    unittest.main()
