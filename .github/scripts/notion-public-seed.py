"""One-shot empty public catalog bootstrap; never update, adopt or delete rows."""
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
from urllib.error import HTTPError
import urllib.parse as parse
import urllib.request as web
import uuid
from pathlib import Path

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


def client(base, token=None):
    opener = web.build_opener(NoRedirect)
    headers = {"Accept": "application/json", "User-Agent": "Ox0-Hub"}
    if token:
        headers.update({"Authorization": "Bearer " + token, "Notion-Version": "2026-12-01",
                        "Content-Type": "application/json"})

    last = 0.0

    def call(method, path, body=None):
        nonlocal last
        if token:
            time.sleep(max(0, last + 0.4 - time.monotonic()))
            last = time.monotonic()
        require(path.startswith("/") and not path.startswith("//"))
        data = None if body is None else json.dumps(body).encode()
        with opener.open(web.Request(base + path, data=data, method=method, headers=headers), timeout=15) as result:
            data = result.read(2_000_001)
            require(len(data) <= 2_000_000)
            return json.loads(data)
    return call


def guard(env):
    sha = env["OX0_PUBLIC_SEED_SHA"]
    require(re.fullmatch(r"[a-f0-9]{40}", sha) and sha == env["GITHUB_SHA"] == env["GITHUB_WORKFLOW_SHA"])
    require(all(env.get(k) == v for k, v in {
        "GITHUB_REPOSITORY": REPO, "GITHUB_ACTOR_ID": "7198776",
        "GITHUB_REF": "refs/heads/experiment/ox0-notion-read", "GITHUB_EVENT_NAME": "push",
        "GITHUB_RUN_ATTEMPT": "1", "OX0_PUBLIC_SEED_ON": "true"}.items()))


def validate(man, policy_data, now):
    require(set(man) == {"schema", "scope", "policy_sha256", "observed_at", "projects"}
            and man["schema"] == "ox0-public-catalog-v1" and man["scope"] == "ep-public-hub-v1"
            and man["policy_sha256"] == hashlib.sha256(policy_data).hexdigest())
    age = (now - dt.datetime.fromisoformat(man["observed_at"])).total_seconds()
    projects = man["projects"]
    require(0 <= age <= 300 and isinstance(projects, list) and 1 <= len(projects) <= 25)
    for row in projects:
        require(set(row) == {"source_id", "name", "repository", "language"}
                and re.fullmatch(r"github-repository:[1-9][0-9]{0,23}", row["source_id"])
                and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", row["name"]) and row["name"] not in (".", "..")
                and row["repository"] == f"https://github.com/{OWNER}/{row['name']}"
                and (row["language"] is None or re.fullmatch(r"[A-Za-z0-9#+. -]{1,64}", row["language"])))
    for field in ("source_id", "repository"):
        require(len({row[field].lower() for row in projects}) == len(projects))
    return projects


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
            and ans["request_status"]["type"] == "complete" and not ans["request_status"].get("incomplete_reason")
            and isinstance(ans["results"], list) and len(ans["results"]) <= 25)
    ids = set()
    for row in ans["results"]:
        require(row["object"] == "page" and row["parent"]["type"] == "data_source_id"
                and uuid_text(row["parent"]["data_source_id"]) == source
                and row["in_trash"] is False)
        ident = uuid_text(row["id"])
        require(ident not in ids)
        ids.add(ident)
    return ids


def rich(value):
    return [] if value is None else [{"type": "text", "text": {"content": value}}]


def props_for(row, kind):
    return {"Name": {"title": rich(row["name"])}, "Repository": {"url": row["repository"]},
            "Language": {"rich_text": rich(row["language"])}, "Kind": {"select": {"name": kind}}}


def verify(page, source, ids, expected):
    require(page["object"] == "page" and page["parent"]["type"] == "data_source_id"
            and uuid_text(page["parent"]["data_source_id"]) == source
            and page["in_trash"] is False and page["is_archived"] is False and page["public_url"] is None)
    for name, kind in FIELDS.items():
        prop = page["properties"][name]
        require(prop["type"] == kind and prop["id"] == ids[name])
        value = prop[kind]
        if kind in {"title", "rich_text"}:
            value = [{"type": "text", "text": {"content": v["text"]["content"]}} for v in value
                     if v["type"] == "text" and v["text"].get("link") is None]
            require(len(value) == len(prop[kind]))
        elif kind == "select":
            value = {"name": value["name"]}
        require(value == expected[name][kind])
    return uuid_text(page["id"])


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


def seed(notion, github, source, database, landing, projects, managed_forks):
    path, ids = draft_target(notion, source, database, landing)
    query = path + "/query"
    require(not inventory(notion, query, source))
    intended = []
    for row in projects:
        repo = github("GET", "/repos/" + OWNER + "/" + parse.quote(row["name"], safe=""))
        require(repo["visibility"] == "public" and repo["private"] is False and repo["archived"] is False
                and repo["html_url"] == row["repository"] and repo["full_name"] == OWNER + "/" + row["name"]
                and f"github-repository:{repo['id']}" == row["source_id"]
                and (repo["fork"] is False or (repo["fork"] is True and row["name"].lower() in managed_forks)))
        intended.append(props_for(row, "Maintained fork" if repo["fork"] else "Original"))
    require(catalog(notion, source, database) == (path, ids) and not inventory(notion, query, source))
    seen = set()
    for props in intended:
        require(inventory(notion, query, source) == seen)
        receipt = notion("POST", "/pages", {"parent": {"type": "data_source_id", "data_source_id": source},
                                          "properties": props})
        page_id = verify(receipt, source, ids, props)
        require(page_id not in seen)
        projection = parse.urlencode([("filter_properties", name) for name in ids])
        require(verify(notion("GET", "/pages/" + page_id + "?" + projection), source, ids, props) == page_id)
        seen.add(page_id)
    require(inventory(notion, query, source) == seen)
    return len(seen)


def main():
    env = os.environ
    try:
        guard(env)
        policy = Path(sys.argv[2]).read_bytes()
        rows = validate(json.loads(Path(sys.argv[1]).read_bytes()), policy, dt.datetime.now(dt.timezone.utc))
        source = uuid_text(env["NOTION_PUBLIC_SOURCE_ID"])
        database = uuid_text(env["NOTION_PUBLIC_DATABASE_ID"])
        landing = uuid_text(env["NOTION_PUBLIC_LANDING_ID"])
        token = env["NOTION_PUBLIC_WRITE_TOKEN"]
        require(token and len({source, database, landing}) == 3)
        count = seed(client("https://api.notion.com/v1", token), client("https://api.github.com"), source, database,
                     landing, rows, set(json.loads(policy)["discovery"]["notion_managed_forks"]))
    except Exception as error:
        if isinstance(error, HTTPError):
            error.close()
        print("FAIL: public catalog seed did not finish; keep unpublished and inspect before any retry", file=sys.stderr)
        return 1
    print(f"Public catalog seeded and read back: {count} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
