from email.message import Message
from io import BytesIO
from pathlib import Path
import runpy
from urllib.error import HTTPError
from urllib.response import addinfourl
import unittest
from unittest.mock import patch

INSPECT = runpy.run_path(str(Path(__file__).with_name("notion-public-draft-check.py")))["inspect_draft"]

DB = "10000000-0000-0000-0000-000000000001"
DS = "20000000-0000-0000-0000-000000000001"
LANDING = "50000000-0000-0000-0000-000000000001"


class Fixture:
    def __init__(self):
        self.rows = []
        self.calls = []
        self.more = False
        self.hidden = False
        self.published = False
        self.wrong_db = False
        self.corrupt_read = False
        self.fork = False
        self.incomplete = False

    def notion(self, method, path, body=None):
        self.calls.append((method, path))
        props = {"Name": {"id": "title", "type": "title"},
                 "Repository": {"id": "r", "type": "url"},
                 "Language": {"id": "l", "type": "rich_text"},
                 "Kind": {"id": "k", "type": "select"}}
        props["Kind"]["select"] = {"options": [{"name": "Original"}, {"name": "Maintained fork"}]}
        if path == "/pages/" + LANDING:
            return {"object": "page", "id": LANDING, "parent": {"type": "workspace", "workspace": True},
                    "public_url": None, "public_url": None, "in_trash": False}
        if path.startswith("/databases/"):
            return {"object": "database", "id": DB, "public_url": None, "in_trash": False,
                    "parent": {"type": "page_id", "page_id": LANDING},
                    "public_url": "https://example.test/" if self.published else None, "data_sources": [{"id": DS}]}
        if path.endswith("/query"):
            return {"object": "list", "has_more": self.more, "next_cursor": None, "results": self.rows[:],
                    "request_status": {"type": "incomplete" if self.incomplete else "complete"}}
        if path.startswith("/data_sources/"):
            return {"object": "data_source", "id": DS, "public_url": None, "in_trash": False,
                    "parent": {"type": "database_id", "database_id": DS if self.wrong_db else DB},
                    "properties": props}
        raise AssertionError("unexpected transport request")


class MainDraftCheck(unittest.TestCase):
    def setUp(self):
        sha = "a" * 40
        self.env = {
            "GITHUB_WORKFLOW_SHA": sha, "GITHUB_SHA": sha,
            "GITHUB_REPOSITORY": "luceat-lux-vestra/ox0-uk", "GITHUB_ACTOR_ID": "7198776",
            "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_RUN_ATTEMPT": "1", "OX0_NOTION_DRAFT_CHECK_ON": "true",
            "NOTION_PUBLIC_SOURCE_ID": DS, "NOTION_PUBLIC_DATABASE_ID": DB,
            "NOTION_PUBLIC_LANDING_ID": LANDING, "NOTION_PUBLIC_TOKEN": "private-fixture-token",
        }
        self.fixture = Fixture()
        self.queries = 0
        self.transform = lambda data, method, path: data

    def fake_client(self, token):
        self.assertEqual(token, "private-fixture-token")

        def read_notion(method, path, body=None):
            if method != "GET":
                self.assertEqual((method, path, body), ("POST", f"/data_sources/{DS}/query",
                                                        {"page_size": 26, "archive_status": "all"}))
                self.queries += 1
            data = self.fixture.notion(method, path, body)
            return self.transform(data, method, path)
        return read_notion

    def check(self, expected):
        self.assertEqual(INSPECT(self.env, self.fake_client), expected)
        self.assertNotIn(("POST", "/pages"), self.fixture.calls)

    def test_empty_draft_is_read_once(self):
        self.check((0, "PASS readonly=true draft=true rows=0 writes=0"))
        self.assertEqual(self.queries, 1)

    def test_existing_row_is_counted_not_adopted(self):
        self.fixture.rows = [{
            "object": "page", "id": "30000000-0000-0000-0000-000000000001",
            "public_url": None, "in_trash": False, "parent": {"type": "data_source_id", "data_source_id": DS},
        }]
        self.check((0, "PASS readonly=true draft=true rows=1 writes=0"))
        self.assertEqual(len(self.fixture.rows), 1)

    def test_out_of_scope_execution_never_opens_transport(self):
        for key, wrong in (("GITHUB_REF", "refs/heads/experiment/ox0-notion-read"),
                           ("GITHUB_EVENT_NAME", "push"), ("GITHUB_RUN_ATTEMPT", "2"),
                           ("GITHUB_ACTOR_ID", "1"), ("GITHUB_WORKFLOW_SHA", "b" * 40),
                           ("OX0_NOTION_DRAFT_CHECK_ON", "false")):
            with self.subTest(key=key), patch.dict(self.env, {key: wrong}):
                calls = []
                def never_open(*args):
                    calls.append(args)
                    raise AssertionError("guard admitted invocation")
                self.assertEqual(INSPECT(self.env, never_open),
                                 (1, "BLOCKED stage=guard category=invariant"))
                self.assertEqual(calls, [])

    def check_rejected_landing(self, **changes):
        self.transform = lambda data, method, path: (
            {**data, **changes} if path == "/pages/" + LANDING else data
        )
        self.check((1, "BLOCKED stage=landing category=invariant"))
        self.assertEqual(self.fixture.calls, [("GET", "/pages/" + LANDING)])
        self.assertEqual(self.queries, 0)

    def test_public_landing_stops_before_database(self):
        self.check_rejected_landing(public_url="https://example.test/landing")

    def test_trashed_landing_stops_before_database(self):
        self.check_rejected_landing(in_trash=True)

    def test_published_or_wrong_parent_stops_before_inventory(self):
        for field, stage in (("published", "database"), ("wrong_db", "schema")):
            with self.subTest(field=field):
                self.fixture = Fixture()
                setattr(self.fixture, field, True)
                self.check((1, f"BLOCKED stage={stage} category=invariant"))
                self.assertEqual(self.queries, 0)

    @staticmethod
    def inventory_row(number):
        return {"object": "page", "id": f"30000000-0000-0000-0000-{number:012d}",
                "public_url": None, "in_trash": False, "parent": {"type": "data_source_id", "data_source_id": DS}}

    def test_inventory_bound_is_inclusive_and_fails_closed(self):
        self.fixture.rows = [self.inventory_row(i) for i in range(25)]
        self.check((0, "PASS readonly=true draft=true rows=25 writes=0"))
        self.fixture.rows.append(self.inventory_row(25))
        self.check((1, "BLOCKED stage=inventory category=invariant"))

    def test_duplicate_or_wrong_parent_rows_are_rejected(self):
        row = self.inventory_row(1)
        wrong_parent = dict(self.inventory_row(2),
                            parent={"type": "data_source_id", "data_source_id": LANDING})
        for rows in ([row, row.copy()], [row, wrong_parent]):
            with self.subTest(rows=rows):
                self.fixture.rows = rows
                self.check((1, "BLOCKED stage=inventory category=invariant"))

    def test_schema_mismatch_stops_before_inventory(self):
        def invalid_schema(data, method, path):
            if path == "/data_sources/" + DS:
                data["properties"]["Repository"]["type"] = "rich_text"
            return data

        self.transform = invalid_schema
        self.check((1, "BLOCKED stage=schema category=invariant"))
        self.assertEqual(self.queries, 0)

    def test_http_redirect_is_never_followed(self):
        transport = INSPECT.__globals__["web"]
        requests = []

        class RedirectFixture(transport.HTTPSHandler):
            def https_open(self, request):
                requests.append(request.full_url)
                headers = Message()
                headers["Location"] = "https://unexpected.invalid/"
                response = addinfourl(BytesIO(b"redirect"), headers, request.full_url, 302)
                response.msg = "Found"
                return response

        build_opener = transport.build_opener
        with patch.object(transport, "build_opener",
                          side_effect=lambda *handlers: build_opener(*handlers, RedirectFixture())):
            self.assertEqual(INSPECT(self.env),
                             (1, "BLOCKED stage=landing category=http status=302"))
        self.assertEqual(requests, ["https://api.notion.com/v1/pages/" + LANDING])

    def test_incomplete_inventory_is_a_failure(self):
        self.fixture.incomplete = True
        self.check((1, "BLOCKED stage=inventory category=invariant"))

    def test_adapter_never_forwards_create_patch_or_arbitrary_get(self):
        for method, path in (("POST", "/pages"), ("PATCH", "/pages/" + LANDING),
                             ("GET", "/pages/other")):
            with self.subTest(method=method), patch.dict(
                INSPECT.__globals__, draft_target=lambda call, *_: call(method, path)
            ):
                self.check((1, "BLOCKED stage=connection_config category=unexpected"))
                self.assertEqual(self.fixture.calls, [])

    def test_optional_query_status_accepts_only_a_complete_envelope(self):
        # The provider SDK makes request_status optional, but a capped response
        # must have an explicit incomplete marker. Pagination remains mandatory.
        def without_status(data, method, path):
            return {k: v for k, v in data.items() if k != "request_status"} if path.endswith("/query") else data
        self.transform = without_status
        self.check((0, "PASS readonly=true draft=true rows=0 writes=0"))
        self.fixture.more = True
        self.check((1, "BLOCKED stage=inventory category=invariant"))

    def test_explicit_invalid_query_status_is_never_ignored(self):
        bad_statuses = (
            None, {}, "complete",
            {"type": "incomplete", "incomplete_reason": "query_result_limit_reached"},
            {"type": "complete", "incomplete_reason": "query_result_limit_reached"},
        )
        for status in bad_statuses:
            with self.subTest(status=status):
                self.transform = lambda data, method, path: (
                    dict(data, request_status=status) if path.endswith("/query") else data
                )
                self.check((1, "BLOCKED stage=inventory category=invariant"))

    def test_http_failure_reveals_no_target_or_error_body(self):
        body = BytesIO(b"notion fixture response")
        def fail(data, method, path):
            raise HTTPError("private URL", 403, "private body", {}, body)
        self.transform = fail
        self.check((1, "BLOCKED stage=landing category=http status=403"))
        self.assertTrue(body.closed)

    def test_published_inventory_row_is_rejected(self):
        self.fixture.rows = [{
            "object": "page", "id": "30000000-0000-0000-0000-000000000001",
            "parent": {"type": "data_source_id", "data_source_id": DS},
            "public_url": "https://example.test/row",
            "in_trash": False,
        }]
        self.check((1, "BLOCKED stage=inventory category=invariant"))

    def test_missing_public_url_on_inventory_row_is_rejected(self):
        self.fixture.rows = [{
            "object": "page", "id": "30000000-0000-0000-0000-000000000001",
            "parent": {"type": "data_source_id", "data_source_id": DS},
            "in_trash": False,
        }]
        self.check((1, "BLOCKED stage=inventory category=response_or_input_shape"))



if __name__ == "__main__":
    unittest.main()
