import copy
import importlib.util
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.error import HTTPError
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("seed", Path(__file__).with_name("notion-public-seed.py"))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
DB = "10000000-0000-0000-0000-000000000001"
DS = "20000000-0000-0000-0000-000000000001"
LANDING = "50000000-0000-0000-0000-000000000001"
REPO = {"name": "example", "source_id": "github-repository:10",
        "repository": "https://github.com/" + mod.OWNER + "/example", "language": None}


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

    def github(self, method, path):
        self.calls.append((method, "github"))
        return {"private": self.hidden, "visibility": "public", "archived": False,
                "fork": self.fork, "full_name": mod.OWNER + "/example", "id": 10, "html_url": REPO["repository"]}

    def notion(self, method, path, body=None):
        self.calls.append((method, path))
        props = {k: {"id": k, "type": t} for k, t in mod.FIELDS.items()}
        props["Kind"]["select"] = {"options": [{"name": "Original"}, {"name": "Maintained fork"}]}
        if path == "/pages/" + LANDING:
            return {"object": "page", "id": LANDING, "parent": {"type": "workspace", "workspace": True},
                    "public_url": None, "in_trash": False}
        if path.startswith("/databases/"):
            return {"object": "database", "id": DB, "in_trash": False,
                    "parent": {"type": "page_id", "page_id": LANDING},
                    "public_url": "https://example.test/" if self.published else None, "data_sources": [{"id": DS}]}
        if path.endswith("/query"):
            return {"object": "list", "has_more": self.more, "next_cursor": None, "results": self.rows[:],
                    "request_status": {"type": "incomplete" if self.incomplete else "complete"}}
        if path.startswith("/data_sources/"):
            return {"object": "data_source", "id": DS, "in_trash": False,
                    "parent": {"type": "database_id", "database_id": DS if self.wrong_db else DB},
                    "properties": props}
        if method == "POST":
            self.assert_path(path, "/pages")
            for key, value in body["properties"].items():
                props[key].update(value)
            page = {"object": "page", "id": "30000000-0000-0000-0000-000000000001",
                    "parent": body["parent"], "in_trash": False, "is_archived": False, "public_url": None,
                    "properties": props}
            self.rows.append(page)
            return page
        result = copy.deepcopy(self.rows[0])
        if self.corrupt_read:
            result["properties"]["Repository"]["url"] = "https://example.test"
        return result

    @staticmethod
    def assert_path(actual, expected):
        if actual != expected:
            raise AssertionError(actual)

    def seed(self, managed=()):
        return mod.seed(self.notion, self.github, DS, DB, LANDING, [REPO], managed)


class Tests(unittest.TestCase):
    def test_http_json_contract_and_denied_redirect(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers["Authorization"], self.headers["Notion-Version"], body))
                self.send_response(200 if self.path == "/pages" else 307)
                if self.path != "/pages":
                    self.send_header("Location", "/pages")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                call = mod.client(f"http://127.0.0.1:{server.server_port}", "fixture-token")
                self.assertEqual(call("POST", "/pages", {"fixture": True}), {"ok": True})
                with self.assertRaises(HTTPError) as failure:
                    call("POST", "/redirect", {"fixture": True})
                failure.exception.close()
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual([r[0] for r in requests], ["/pages", "/redirect"])
        self.assertEqual(requests[0][1:], ("Bearer fixture-token", "2026-12-01", {"fixture": True}))

    def test_seed_and_no_replay(self):
        f = Fixture()
        self.assertEqual(f.seed(), 1)
        self.assertTrue(any(m == "GET" and p.startswith("/pages/" + f.rows[0]["id"] + "?") for m, p in f.calls))
        with self.assertRaises(ValueError):
            f.seed()
        self.assertEqual(f.calls.count(("POST", "/pages")), 1)

    def test_before_insert_blocks(self):
        for state in ("more", "hidden", "published", "wrong_db", "fork", "incomplete"):
            with self.subTest(state=state):
                f = Fixture()
                setattr(f, state, True)
                with self.assertRaises(ValueError):
                    f.seed()
                self.assertNotIn(("POST", "/pages"), f.calls)

    def test_approved_fork_label(self):
        f = Fixture()
        f.fork = True
        self.assertEqual(f.seed({"example"}), 1)
        self.assertEqual(f.rows[0]["properties"]["Kind"]["select"]["name"], "Maintained fork")

    def test_readback_failure_preserves_created_row_without_replay(self):
        f = Fixture()
        f.corrupt_read = True
        with self.assertRaises(ValueError):
            f.seed()
        with self.assertRaises(ValueError):
            f.seed()
        self.assertEqual(f.calls.count(("POST", "/pages")), 1)

    def test_guard_rejects_mismatched_sha_and_rerun(self):
        sha = "a" * 40
        env = {"OX0_PUBLIC_SEED_SHA": sha, "GITHUB_WORKFLOW_SHA": sha, "GITHUB_SHA": sha,
               "GITHUB_REPOSITORY": mod.REPO, "GITHUB_ACTOR_ID": "7198776",
               "GITHUB_REF": "refs/heads/experiment/ox0-notion-read", "GITHUB_EVENT_NAME": "push",
               "GITHUB_RUN_ATTEMPT": "1", "OX0_PUBLIC_SEED_ON": "true"}
        mod.guard(env)
        for key in env:
            with self.subTest(key=key), self.assertRaises(ValueError):
                mod.guard(dict(env, **{key: "x"}))


if __name__ == "__main__":
    unittest.main()
