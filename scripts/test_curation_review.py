"""Regression fixtures for final review findings, using no network."""
from email.message import Message
from http.client import HTTPResponse, IncompleteRead
from io import BytesIO
import json
import sys
from urllib.error import HTTPError
from hashlib import sha256
from datetime import datetime, timezone
from copy import deepcopy
import unittest
from unittest.mock import patch, MagicMock

import curation_core as core
import github_source as gh
import curation_http as transport
from curation_test_fixtures import publication_sources
import advanced_curation as ac
import portfolio_source as portfolio
import public_source as publics
import repository_source as repositories
import curation_publish as pub
from test_focus_curation import Scripted
import validate_site as vs

NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)


def response(data=b"{}", length=None, error=None, url="https://ek.ox0.uk/test"):
    res = MagicMock()
    res.__enter__.return_value = res
    res.headers = Message()
    res.status = 200
    if length is not None:
        res.headers["Content-Length"] = str(length)
    res.geturl.return_value = url
    res.read.return_value = data
    if error is not None:
        res.read.side_effect = error
    return res


class TransportTest(unittest.TestCase):
    def setUp(self):
        self.p = ac.load()

    def test_bounded_read_requires_complete_declared_length(self):
        self.assertEqual(transport.read_bounded(response(length=2), 10), b"{}")
        self.assertEqual(transport.read_bounded(response(), 10), b"{}")
        for res in (response(length=3), response(length=11), response(length="invalid"),
                    response(data=b"01234567890")):
            with self.assertRaises(core.CollectionError):
                transport.read_bounded(res, 10)

    def test_feed_incomplete_chunk_and_length_route_to_collection_error(self):
        url = "https://ek.ox0.uk/test"
        for res in (response(error=IncompleteRead(b"{}")), response(length=3)):
            opener = MagicMock()
            opener.open.return_value = res
            with self.assertRaises(core.CollectionError):
                publics.request_public(opener, url, "ek.ox0.uk", 10, "application/json", 1)
        opener = MagicMock()
        opener.open.return_value = response(length=2)
        self.assertEqual(publics.request_public(opener, url, "ek.ox0.uk", 10, "application/json", 1), b"{}")

    def test_public_request_requires_full_representation(self):
        url = "https://ek.ox0.uk/test"
        for status, content_range in ((206, None), (200, "bytes 0-1/10"), (200, ""), (204, None)):
            res = response(length=2)
            res.status = status
            if content_range is not None:
                res.headers["Content-Range"] = content_range
            opener = MagicMock()
            opener.open.return_value = res
            with self.assertRaisesRegex(core.CollectionError, "full HTTP 200"):
                publics.request_public(opener, url, "ek.ox0.uk", 10, "application/json", 1)
            res.read.assert_not_called()
        self.assertIsNone(publics.public_url("https://ek.ox0.uk/caf\u00e9", "ek.ox0.uk"))
        self.assertEqual(publics.public_url("https://ek.ox0.uk/caf%C3%A9", "ek.ox0.uk"),
                         "https://ek.ox0.uk/caf%C3%A9")

    def test_live_verification_requires_identity_content_encoding(self):
        url = "https://ek.ox0.uk/test"
        for headers in (["gzip"], [""], ["identity", "br"], ["identity, gzip"]):
            res = response(length=2)
            for value in headers:
                res.headers["Content-Encoding"] = value
            opener = MagicMock()
            opener.open.return_value = res
            with self.subTest(headers=headers), self.assertRaisesRegex(core.CollectionError, "identity content encoding"):
                publics.request_public(opener, url, "ek.ox0.uk", 10, "application/json", 1, live=True)
            res.read.assert_not_called()
        for headers in ([], ["Identity"]):
            res = response(length=2)
            for value in headers:
                res.headers["Content-Encoding"] = value
            opener = MagicMock()
            opener.open.return_value = res
            self.assertEqual(publics.request_public(opener, url, "ek.ox0.uk", 10, "application/json", 1, live=True), b"{}")

    def test_chunked_wire_framing_requires_complete_terminator(self):
        class Socket:
            def __init__(self, data):
                self.data = data

            def makefile(self, *args):
                return BytesIO(self.data)

        header = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        for body, good in (
            (b"3\r\nabc\r\n0\r\n\r\n", True),
            (b"3;name=value\r\nabc\r\n0\r\nX-Check: yes\r\n\r\n", True),
            (b"3\r\nabc\r\n0\r\n", False),
            (b"3\r\nabc\r\n0\r\nX-Check: yes\r\n", False),
            (b"3\r\nabc\n0\r\n\r\n", False),
            (b"4\r\nabc", False),
            (b"+3\r\nabc\r\n0\r\n\r\n", False),
            (b"4\r\nabcd\r\n0\r\n\r\n", False),
        ):
            with self.subTest(body=body), HTTPResponse(Socket(header + body)) as res:
                res.begin()
                if good:
                    self.assertEqual(transport.read_bounded(res, 3), b"abc")
                else:
                    with self.assertRaises(core.CollectionError):
                        transport.read_bounded(res, 3)
        for fields in (b"Content-Length: 3\r\n", b"Transfer-Encoding: chunked\r\n"):
            with HTTPResponse(Socket(header[:-2] + fields + b"\r\n0\r\n\r\n")) as res:
                res.begin()
                with self.assertRaisesRegex(core.CollectionError, "invalid response framing"):
                    transport.read_bounded(res, 3)

    def test_url_worker_boundary(self):
        prefix = "https://ek.ox0.uk/"
        url = prefix + "a" * (publics.MAX_PUBLIC_URL_BYTES - len(prefix))
        self.assertEqual(publics.public_url(url, "ek.ox0.uk"), url)
        self.assertIsNone(publics.public_url(url + "a", "ek.ox0.uk"))
        client = publics.FeedClient(self.p)
        with patch.object(publics, "run_public_worker") as worker:
            with self.assertRaises(core.CollectionError):
                client.get(url + "a", "ek.ox0.uk", 10, "text/html")
            worker.assert_not_called()

    def test_malformed_release_flags_never_cached(self):
        class API:
            def pages(self, path):
                return [dict(id=1, draft=False, prerelease="false")]
        api = API()
        evidence = repositories.ReleaseEvidence(api)
        with self.assertRaisesRegex(core.CollectionError, "invalid release flags"):
            evidence.get(101, "example/project")
        api.pages = lambda path: [dict(id=1, draft=False, prerelease=True)]
        self.assertEqual(evidence.get(101, "example/project"), ())

    def test_public_worker_has_hard_deadline(self):
        with self.assertRaisesRegex(core.CollectionError, "deadline exceeded"):
            publics.run_public_worker([sys.executable, "-c", "import time; time.sleep(10)"], 0.2, 10)
        self.assertEqual(publics.run_public_worker(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'{}')"], 5, 10), b"{}")

    def test_public_client_admission_precedes_worker(self):
        client = publics.FeedClient(self.p)
        with patch.object(publics, "run_public_worker", return_value=b"{}") as run:
            with self.assertRaises(core.CollectionError):
                client.get("https://evil.example/test", "ek.ox0.uk", 10, "application/json")
            run.assert_not_called()
            self.assertEqual(client.get("https://ek.ox0.uk/test", "ek.ox0.uk", 10, "application/json"), b"{}")
            args = run.call_args.args
            self.assertEqual(args[1:], (client.timeout, 10))
            self.assertIn("https://ek.ox0.uk/test", args[0])

    def test_live_matches_incomplete_response_is_false(self):
        self.p["publication"]["max_live_file_bytes"] = 10
        self.p["collection"]["timeout_seconds"] = 5
        files = {name: sha256(b"{}").hexdigest() for name in vs.PUBLIC}
        opener = MagicMock()

        def worker(command, timeout, limit):
            url, host, declared_limit, accept, declared_timeout, mode = command[2:]
            self.assertEqual(mode, "live")
            self.assertEqual((timeout, limit), (5, 10))
            self.assertEqual((float(declared_timeout), int(declared_limit)), (timeout, limit))
            return publics.request_public(opener, url, host, limit, accept, timeout, live=True)

        with patch.object(publics, "run_public_worker", side_effect=worker) as run:
            for kwargs in ({"error": IncompleteRead(b"{}")}, {"length": 3}):
                with self.subTest(kwargs=kwargs):
                    opener.open.side_effect = lambda req, **kw: response(url=req.full_url, **kwargs)
                    self.assertFalse(pub.live_matches(self.p, files))
            opener.open.side_effect = lambda req, **kw: response(length=2, url=req.full_url)
            run.reset_mock()
            self.assertTrue(pub.live_matches(self.p, files))
            self.assertEqual(run.call_count, len(vs.PUBLIC))
            self.assertEqual({call.args[0][2] for call in run.call_args_list},
                             {vs.CANONICAL + ("" if name == "index.html" else name) for name in vs.PUBLIC})
            request = opener.open.call_args.args[0]
            self.assertEqual(request.get_header("Cache-control"), "no-cache")
            self.assertEqual(request.get_header("Accept-encoding"), "identity")
            self.assertEqual(request.get_header("User-agent"), "ox0-public-verification")

    def test_live_matches_hard_deadline_and_verification_retry(self):
        self.p["collection"]["timeout_seconds"] = 1
        self.p["publication"].update(max_live_file_bytes=10, verification_attempts=2,
                                     verification_interval_seconds=1)
        files = {name: sha256(b"{}").hexdigest() for name in vs.PUBLIC}
        run = publics.run_public_worker

        def slow_worker(command, timeout, limit):
            # Simulate a body that keeps producing data but never completes
            # within the configured wall-clock request deadline.
            return run([sys.executable, "-c",
                        "import sys,time; [(sys.stdout.buffer.write(b'x'), sys.stdout.flush(), time.sleep(0.1)) for _ in range(100)]"],
                       timeout, limit)

        with patch.object(publics, "run_public_worker", side_effect=slow_worker) as worker:
            self.assertFalse(pub.live_matches(self.p, files))
            worker.assert_called_once()
        with patch.object(publics, "run_public_worker",
                          side_effect=[core.CollectionError("public source deadline exceeded")] +
                                      [b"{}"] * len(vs.PUBLIC)) as worker, \
             patch.object(pub.time, "sleep") as sleep:
            pub.verify(self.p, files, budget_seconds=30)
            sleep.assert_called_once_with(1)
            self.assertEqual(worker.call_count, len(vs.PUBLIC) + 1)

    def test_live_match_uses_remaining_deadline_and_rejects_late_result(self):
        self.p["collection"]["timeout_seconds"] = 40
        self.p["publication"]["max_live_file_bytes"] = 10
        files = {name: sha256(b"{}").hexdigest() for name in vs.PUBLIC}
        with patch.object(pub.time, "monotonic", side_effect=[0, 36, 36, 48]), \
             patch.object(publics, "fetch_live_file", return_value=b"{}") as fetch:
            self.assertFalse(pub.live_matches(self.p, files, deadline=45))
            self.assertEqual([call.args[2] for call in fetch.call_args_list], [40, 9])
        with patch.object(pub.time, "monotonic", return_value=45), \
             patch.object(publics, "fetch_live_file") as fetch:
            self.assertFalse(pub.live_matches(self.p, files, deadline=45))
            fetch.assert_not_called()

    def test_retry_transport_and_rate_limit_share_budget(self):
        self.p["collection"].update(max_retries=2, max_rate_wait_seconds=10)
        api = gh.GitHub(self.p)
        headers = Message()
        headers["Retry-After"] = str(self.p["collection"]["max_rate_wait_seconds"])
        error = HTTPError(gh.API + "/test", 429, "rate limited", headers, BytesIO(b""))
        with patch.object(api.opener, "open", side_effect=[error, TimeoutError()]) as opened, \
             patch.object(gh.time, "sleep") as sleep, self.assertRaises(core.CollectionError):
            api.get("/test")
        sleep.assert_called_once_with(self.p["collection"]["max_rate_wait_seconds"])
        self.assertEqual(opened.call_count, 2)

    def test_closure_transport_fixed_read_query_and_partial_error_rejection(self):
        self.p["collection"]["max_response_bytes"] = 4096
        api = gh.GitHub(self.p, "fixture-token")
        result = {"nameWithOwner": "upstream/product"}
        data = {"data": {"repository": result}}
        with patch.object(api.opener, "open", return_value=response(
                data=json.dumps(data).encode("utf-8"))) as opened:
            self.assertEqual(api.issue_closure("upstream/product", 12), result)
            request = opened.call_args.args[0]
            self.assertEqual(request.full_url, gh.API + "/graphql")
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(json.loads(request.data), {
                "query": gh.ISSUE_CLOSURE_QUERY,
                "variables": {"owner": "upstream", "name": "product", "number": 12}})
            self.assertEqual(request.get_header("Content-type"), "application/json")
        for bad in ({"data": data["data"], "errors": [{"message": "partial"}]},
                    {"data": None}, {"data": {"repository": None}},
                    {"errors": [{"message": "denied"}]}):
            with self.subTest(bad=bad), patch.object(api.opener, "open", return_value=response(
                    data=json.dumps(bad).encode("utf-8"))), self.assertRaises(core.CollectionError):
                api.issue_closure("upstream/product", 12)
        no_token = gh.GitHub(self.p)
        with patch.object(no_token.opener, "open") as opened, self.assertRaises(core.CollectionError):
            no_token.issue_closure("upstream/product", 12)
        opened.assert_not_called()

    def test_pr_file_budget_separate_and_covers_configured_limit(self):
        limits = self.p["collection"]
        self.assertGreaterEqual(limits["max_pr_file_pages"] * limits["page_size"], limits["max_pr_files"])
        api = Scripted([[{"id": i}, {"id": i+1}] for i in range(0, 60, 2)])
        api.limits["max_pr_file_pages"] = 30
        self.assertEqual(len(api.pages("/repos/example/product/pulls/7/files", expected=60)), 60)
        self.assertEqual(len(api.calls), 30)
        with self.assertRaisesRegex(core.CollectionError, "pagination cap"):
            Scripted([[{"id": 1}, {"id": 2}], [{"id": 3}, {"id": 4}], [{"id": 5}]]).pages("/repos/example/product/releases")


class SourcePolicyTest(unittest.TestCase):
    def test_writing_locale_cannot_be_removed(self):
        p = ac.load()
        p["advanced"]["publications"].update(sources=publication_sources(), max_title_chars=240)
        writing = next(x for x in p["advanced"]["publications"]["sources"] if x["host"] == "blog.ox0.uk")
        locale = writing.pop("locale_catalogue")
        with patch.object(core, "policy_load", return_value=p), \
             self.assertRaisesRegex(core.CollectionError, "requires public locale"):
            ac.load()
        writing["locale_catalogue"] = locale
        next(x for x in p["advanced"]["publications"]["sources"] if x["host"] != "blog.ox0.uk")["locale_catalogue"] = locale
        with patch.object(core, "policy_load", return_value=p), \
             self.assertRaisesRegex(core.CollectionError, "requires public locale"):
            ac.load()

    def test_empty_readme_excludes_only_confirmed_empty_candidate(self):
        p = ac.load()
        p["advanced"]["portfolio"].update(slots=2, min_score=6,
                                         weights={"documented": 2, "stable_release": 4, "adoption": 1})
        p["projects"] = [{"id": identity, "name": name, "featured": True,
                          "display_name": name, "description": "Synthetic product."}
                         for identity, name in ((101, "empty"), (102, "documented"))]

        class API:
            size = 0
            def get(self, path):
                return {"size": self.size if "/empty/" in path else 1}
            def pages(self, path):
                if "/empty/" in path:
                    raise AssertionError("excluded candidate requested releases")
                return [{"id": 1, "draft": False, "prerelease": False,
                         "published_at": NOW.isoformat()}]

        def meta(api, repo, expected):
            return {"id": expected, "fork": False, "archived": False, "stargazers_count": 0}

        api = API()
        with patch.object(repositories, "repo_meta", side_effect=meta):
            self.assertEqual([row["id"] for row in portfolio.collect_featured(api, p, NOW)], [102])
            for invalid in (None, False, -1, "0", 0.0):
                with self.subTest(size=invalid), self.assertRaises(core.CollectionError):
                    api.size = invalid
                    portfolio.collect_featured(api, p, NOW)

    def test_selected_featured_rechecked_after_other_candidates(self):
        p = ac.load()
        p["advanced"]["portfolio"].update(slots=2, min_score=6,
                                         weights={"documented": 2, "stable_release": 4, "adoption": 1})
        rows = [{"id": identity, "name": "fixture-" + str(identity), "featured": True,
                 "display_name": "Fixture " + str(identity), "description": "Synthetic product."}
                for identity in (101, 102)]
        p["projects"] = rows
        calls = []
        ids = {p["owner"] + "/" + row["name"]: row["id"] for row in rows}
        class API:
            def get(self, path):
                return {"size": 1}
            def pages(self, path):
                return [{"id": 1, "draft": False, "prerelease": False,
                         "published_at": NOW.isoformat()}]
        def meta(api, repo, expected):
            calls.append(repo)
            return {"id": ids[repo], "fork": False, "archived": False, "stargazers_count": 1}
        with patch.object(repositories, "repo_meta", side_effect=meta):
            selected = portfolio.collect_featured(API(), p, NOW)
        self.assertEqual(len(selected), 2)
        self.assertEqual(calls[:4], [repo for repo in ids for _ in range(2)])
        self.assertCountEqual(calls[4:], list(ids))
        def revoked(api, repo, expected):
            value = meta(api, repo, expected)
            if len(calls) > 4:
                value["archived"] = True
            return value
        calls.clear()
        with patch.object(repositories, "repo_meta", side_effect=revoked), \
             self.assertRaises(core.VisibilityError):
            portfolio.collect_featured(API(), p, NOW)


if __name__ == "__main__":
    unittest.main()
