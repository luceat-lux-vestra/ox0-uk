"""Read only the configured unpublished Ox0 catalog; output aggregate results."""
import json
import os
import re
import sys
import time
from urllib.error import HTTPError, URLError
import urllib.request as web
import uuid

FIELDS = {"Name": "title", "Repository": "url", "Language": "rich_text", "Kind": "select"}
OWNER = "luceat-lux-vestra"
REPO = OWNER + "/ox0-uk"


def require(condition):
    if not condition:
        raise ValueError("invalid input or upstream state")


def uuid_text(value):
    return str(uuid.UUID(value))


class NoRedirect(web.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def client(token):
    opener = web.build_opener(NoRedirect)
    headers = {"Accept": "application/json", "User-Agent": "Ox0-Hub"}
    if token:
        headers.update({"Authorization": "Bearer " + token, "Notion-Version": "2026-12-01",
                        "Content-Type": "application/json"})

    last = 0.0

    def call(method, path, body=None):
        nonlocal last
        time.sleep(max(0, last + 0.4 - time.monotonic()))
        last = time.monotonic()
        require(path.startswith("/") and not path.startswith("//"))
        data = None if body is None else json.dumps(body).encode()
        with opener.open(web.Request("https://api.notion.com/v1" + path, data=data, method=method, headers=headers), timeout=15) as result:
            data = result.read(2_000_001)
            require(len(data) <= 2_000_000)
            return json.loads(data)
    return call


def catalog(notion, source, database):
    path = "/data_sources/" + source
    obj = notion("GET", path)
    parent = obj["parent"]
    require(obj["object"] == "data_source" and uuid_text(obj["id"]) == source
            and obj["in_trash"] is False and parent["type"] == "database_id"
            and uuid_text(parent["database_id"]) == database)
    props = obj["properties"]
    require(set(props) == set(FIELDS) and all(props[k]["type"] == t for k, t in FIELDS.items()))
    require({o["name"] for o in props["Kind"]["select"]["options"]} == {"Original", "Maintained fork"})
    ids = {k: v["id"] for k, v in props.items()}
    require(len(set(ids.values())) == len(ids) and all(isinstance(v, str) and v for v in ids.values()))
    return path, ids


def inventory(notion, query, source):
    ans = notion("POST", query, {"page_size": 26, "archive_status": "all"})
    require(ans["object"] == "list" and ans["has_more"] is False and ans["next_cursor"] is None
            and isinstance(ans["results"], list) and len(ans["results"]) <= 25)
    # Notion's SDK declares request_status optional. Capped results always
    # include it with type=incomplete; reject that and any malformed marker.
    if "request_status" in ans:
        status = ans["request_status"]
        require(isinstance(status, dict) and status.get("type") == "complete"
                and status.get("incomplete_reason") is None)
    ids = set()
    for row in ans["results"]:
        require(row["object"] == "page" and row["parent"]["type"] == "data_source_id"
                and uuid_text(row["parent"]["data_source_id"]) == source
                and row.get("public_url") is None
                and row["in_trash"] is False)
        ident = uuid_text(row["id"])
        require(ident not in ids)
        ids.add(ident)
    return ids


def draft_target(notion, source, database, landing):
    root = notion("GET", "/pages/" + landing)
    require(root["object"] == "page" and uuid_text(root["id"]) == landing
            and root["parent"]["type"] == "workspace" and root["parent"]["workspace"] is True
            and root["public_url"] is None and root["in_trash"] is False)
    db = notion("GET", "/databases/" + database)
    require(db["object"] == "database" and uuid_text(db["id"]) == database
            and db["public_url"] is None and db["in_trash"] is False
            and db["parent"]["type"] == "page_id" and uuid_text(db["parent"]["page_id"]) == landing
            and [uuid_text(d["id"]) for d in db["data_sources"]] == [source])
    return catalog(notion, source, database)


def report_error(stage, error):
    if isinstance(error, HTTPError):
        error.close()
        status = error.code
        status = status if type(status) is int and 100 <= status <= 599 else "unknown"
        return f"BLOCKED stage={stage} category=http status={status}"
    if isinstance(error, (URLError, TimeoutError, OSError)):
        category = "transport_or_local_io"
    elif isinstance(error, (KeyError, TypeError, AttributeError, json.JSONDecodeError)):
        category = "response_or_input_shape"
    elif isinstance(error, ValueError):
        category = "invariant"
    else:
        category = "unexpected"
    return f"BLOCKED stage={stage} category={category}"


def inspect_draft(env, make_client=client):
    """Check the target from reviewed default main, with no EP or write step.

    Query is Notion's read operation even though its HTTP verb is POST.
    Every other method/path is denied before the transport sees it.
    """
    stage = "guard"
    try:
        sha = env.get("GITHUB_SHA", "")
        require(re.fullmatch(r"[a-f0-9]{40}", sha))
        require(all(env.get(k) == v for k, v in {
            "GITHUB_WORKFLOW_SHA": sha, "GITHUB_REPOSITORY": REPO,
            "GITHUB_ACTOR_ID": "7198776", "GITHUB_REF": "refs/heads/main",
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ATTEMPT": "1",
            "OX0_NOTION_DRAFT_CHECK_ON": "true",
        }.items()))
        stage = "connection_config"
        source, database, landing = (
            uuid_text(env[k]) for k in (
                "NOTION_PUBLIC_SOURCE_ID", "NOTION_PUBLIC_DATABASE_ID", "NOTION_PUBLIC_LANDING_ID",
            )
        )
        token = env["NOTION_PUBLIC_TOKEN"]
        require(token and len({source, database, landing}) == 3)
        notion = make_client(token)
        allowed_get = {
            "/pages/" + landing: "landing",
            "/databases/" + database: "database",
            "/data_sources/" + source: "schema",
        }
        query = "/data_sources/" + source + "/query"

        def read_only(method, path, body=None):
            nonlocal stage
            if method == "GET" and path in allowed_get and body is None:
                stage = allowed_get[path]
                return notion(method, path)
            if method == "POST" and path == query and body == {"page_size": 26, "archive_status": "all"}:
                stage = "inventory"
                return notion(method, path, body)
            raise RuntimeError("request disallowed by diagnostic")

        draft_target(read_only, source, database, landing)
        count = len(inventory(read_only, query, source))
        # Existing rows are not classified as owned and are never touched.
        return 0, f"PASS readonly=true draft=true rows={count} writes=0"
    except Exception as error:
        return 1, report_error(stage, error)


if __name__ == "__main__":
    status, message = inspect_draft(os.environ)
    print(message, file=sys.stderr if status else sys.stdout)
    sys.exit(status)
