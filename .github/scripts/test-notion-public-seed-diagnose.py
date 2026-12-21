import datetime as dt
import hashlib
from io import BytesIO
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

SCRIPTS = Path(__file__).parent
diag = runpy.run_path(str(SCRIPTS / "notion-public-seed-diagnose.py"))
fixtures = runpy.run_path(str(SCRIPTS / "test-notion-public-seed.py"))
Fixture, DB, DS, LANDING, REPO = (fixtures[k] for k in ("Fixture", "DB", "DS", "LANDING", "REPO"))


class FixtureHarness:

    def setUp(self):
        self.now = dt.datetime(2026, 12, 21, tzinfo=dt.timezone.utc)
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        man, policy = (Path(work.name) / name for name in ("manifest.json", "curation.json"))
        policy.write_text(json.dumps({"discovery": {"notion_managed_forks": []}}))
        man.write_text(json.dumps({
            "schema": "ox0-public-catalog-v1", "scope": "ep-public-hub-v1",
            "policy_sha256": hashlib.sha256(policy.read_bytes()).hexdigest(),
            "observed_at": self.now.isoformat(), "projects": [REPO],
        }))
        self.args = list(map(str, (man, policy)))
        sha = "a" * 40
        self.env = {
            "OX0_PUBLIC_SEED_SHA": sha, "GITHUB_WORKFLOW_SHA": sha, "GITHUB_SHA": sha,
            "GITHUB_REPOSITORY": diag["SEED"]["REPO"], "GITHUB_ACTOR_ID": "7198776",
            "GITHUB_REF": "refs/heads/experiment/ox0-notion-read", "GITHUB_EVENT_NAME": "push",
            "GITHUB_RUN_ATTEMPT": "1", "OX0_PUBLIC_SEED_ON": "true",
            "NOTION_PUBLIC_SOURCE_ID": DS, "NOTION_PUBLIC_DATABASE_ID": DB,
            "NOTION_PUBLIC_LANDING_ID": LANDING, "NOTION_PUBLIC_WRITE_TOKEN": "private-fixture-token",
        }
        self.fixture = Fixture()
        self.queries = 0
        self.transform = lambda data, method, path: data

    def fake_client(self, base, token=None):
        if base == "https://api.github.com" and token is None:
            def read_github(method, path):
                data = self.fixture.github(method, path)
                return self.transform(data, method, path)
            return read_github
        self.assertEqual(base, "https://api.notion.com/v1")
        self.assertEqual(token, "private-fixture-token")

        def read_notion(method, path, body=None):
            if method != "GET":
                self.assertEqual((method, path, body), ("POST", f"/data_sources/{DS}/query",
                                                        {"page_size": 26, "archive_status": "all"}))
                self.queries += 1
            data = self.fixture.notion(method, path, body)
            return self.transform(data, method, path)
        return read_notion



class Diagnostics(FixtureHarness, unittest.TestCase):
    def check(self, expected):
        self.assertEqual(diag["diagnose"](self.args, self.env, self.fake_client, self.now), expected)
        self.assertNotIn(("POST", "/pages"), self.fixture.calls)

    def test_ready_never_calls_create(self):
        self.check((0, "READY readonly=true eligible=1 writes=0"))
        self.assertEqual(self.queries, 3)
        self.assertEqual(self.fixture.rows, [])

    def test_initial_incomplete_and_archived_rows_hold(self):
        cases = ("incomplete", "more")
        for field in cases:
            with self.subTest(field=field):
                self.fixture = Fixture()
                setattr(self.fixture, field, True)
                self.check((1, "BLOCKED stage=initial_inventory category=invariant"))
        self.fixture = Fixture()
        self.fixture.rows = [{"object": "page", "id": "30000000-0000-0000-0000-000000000001",
                              "in_trash": False, "is_archived": True,
                              "parent": {"type": "data_source_id", "data_source_id": DS}}]
        self.check((1, "BLOCKED stage=initial_inventory category=invariant"))

    def test_source_private_does_not_expose_project(self):
        self.fixture.hidden = True
        self.check((1, "BLOCKED stage=github_public_identity category=invariant"))

    def test_existing_archived_source_ownership_and_private_target_checks(self):
        for field, need in (("wrong_db", "schema"), ("published", "database")):
            with self.subTest(field=field):
                self.fixture = Fixture()
                setattr(self.fixture, field, True)
                self.check((1, f"BLOCKED stage={need} category=invariant"))

    def test_response_missing_field_is_sanitized(self):
        self.transform = lambda data, method, path: {} if path.startswith("/pages/") else data
        self.check((1, "BLOCKED stage=landing category=response_or_input_shape"))

    def test_http_status_is_aggregate_and_response_is_closed(self):
        response = BytesIO(b'{"message":"private fixture body"}')
        def transform(data, method, path):
            if path.startswith("/pages/"):
                raise HTTPError("private URL", 404, "private response", {}, response)
            return data
        self.transform = transform
        self.check((1, "BLOCKED stage=landing category=http status=404"))
        self.assertTrue(response.closed)

    def test_transport_secret_is_not_echoed(self):
        def transform(data, method, path):
            if path.startswith("/databases/"):
                raise URLError("detail includes fake token")
            return data
        self.transform = transform
        self.check((1, "BLOCKED stage=database category=transport_or_local_io"))

    def test_precreate_inventory_revalidation(self):
        def transform(data, method, path):
            if path.endswith("/query") and self.queries == 3:
                return {**data, "has_more": True}
            return data
        self.transform = transform
        self.check((1, "BLOCKED stage=precreate_inventory category=invariant"))

    def test_unapproved_notion_and_public_paths_are_not_forwarded(self):
        for perform in (
            lambda notion, github: notion("PATCH", "/pages/" + LANDING, {}),
            lambda notion, github: notion("POST", "/pages", {}),
            lambda notion, github: notion("POST", "/data_sources/" + DS + "/query", {"page_size": 1}),
            lambda notion, github: github("GET", "/repos/wrong/fixture"),
        ):
            with self.subTest(perform=perform), patch.dict(diag["SEED"], seed=lambda n, g, *_: perform(n, g)):
                status, output = diag["diagnose"](self.args, self.env, self.fake_client, self.now)
                self.assertEqual(status, 1)
                self.assertIn("category=unexpected", output)
                self.assertEqual(self.fixture.calls, [])

    def test_ineligible_revision_and_bad_input_stop_before_network(self):
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.check((1, "BLOCKED stage=guard category=invariant"))
        self.env["GITHUB_RUN_ATTEMPT"] = "1"
        del self.env["NOTION_PUBLIC_WRITE_TOKEN"]
        self.check((1, "BLOCKED stage=connection_config category=response_or_input_shape"))
        self.assertEqual(self.fixture.calls, [])


class MainDraftCheck(FixtureHarness, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.env.update(GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="workflow_dispatch",
                        OX0_NOTION_DRAFT_CHECK_ON="true")
        del self.env["OX0_PUBLIC_SEED_ON"]
        del self.env["OX0_PUBLIC_SEED_SHA"]

    def check(self, expected):
        self.assertEqual(diag["inspect_draft"](self.env, self.fake_client), expected)
        self.assertNotIn(("POST", "/pages"), self.fixture.calls)

    def test_empty_draft_is_read_once(self):
        self.check((0, "PASS readonly=true draft=true rows=0 writes=0"))
        self.assertEqual(self.queries, 1)

    def test_existing_row_is_counted_not_adopted(self):
        self.fixture.rows = [{
            "object": "page", "id": "30000000-0000-0000-0000-000000000001",
            "in_trash": False, "parent": {"type": "data_source_id", "data_source_id": DS},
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
                self.assertEqual(diag["inspect_draft"](self.env, never_open),
                                 (1, "BLOCKED stage=guard category=invariant"))
                self.assertEqual(calls, [])

    def test_published_or_wrong_parent_stops_before_inventory(self):
        for field, stage in (("published", "database"), ("wrong_db", "schema")):
            with self.subTest(field=field):
                self.fixture = Fixture()
                setattr(self.fixture, field, True)
                self.check((1, f"BLOCKED stage={stage} category=invariant"))
                self.assertEqual(self.queries, 0)

    def test_incomplete_inventory_is_a_failure(self):
        self.fixture.incomplete = True
        self.check((1, "BLOCKED stage=inventory category=invariant"))

    def test_adapter_never_forwards_create_patch_or_arbitrary_get(self):
        for method, path in (("POST", "/pages"), ("PATCH", "/pages/" + LANDING),
                             ("GET", "/pages/other")):
            with self.subTest(method=method), patch.dict(
                diag["SEED"], draft_target=lambda call, *_: call(method, path)
            ):
                self.check((1, "BLOCKED stage=connection_config category=unexpected"))
                self.assertEqual(self.fixture.calls, [])

    def test_http_failure_reveals_no_target_or_error_body(self):
        body = BytesIO(b"notion fixture response")
        def fail(data, method, path):
            raise HTTPError("private URL", 403, "private body", {}, body)
        self.transform = fail
        self.check((1, "BLOCKED stage=landing category=http status=403"))
        self.assertTrue(body.closed)



if __name__ == "__main__":
    unittest.main()
