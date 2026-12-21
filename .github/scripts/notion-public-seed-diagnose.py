"""Read-only, aggregate-only diagnostic for the protected first catalog seed."""

import datetime as dt
import json
import os
import re
from pathlib import Path
import runpy
import sys
from urllib.error import HTTPError, URLError

SEED = runpy.run_path(str(Path(__file__).with_name("notion-public-seed.py")))


class ReadyToWrite(Exception):
    """The existing seed reached its first create; no request was sent."""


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


def diagnose(args, env, client=SEED["client"], now=None):
    stage = "guard"
    try:
        SEED["require"](len(args) == 2)
        SEED["guard"](env)
        stage = "manifest"
        policy = Path(args[1]).read_bytes()
        rows = SEED["validate"](
            json.loads(Path(args[0]).read_bytes()), policy,
            now if now is not None else dt.datetime.now(dt.timezone.utc),
        )
        forks = set(json.loads(policy)["discovery"]["notion_managed_forks"])
        stage = "connection_config"
        source, database, landing = (
            SEED["uuid_text"](env[k]) for k in (
                "NOTION_PUBLIC_SOURCE_ID", "NOTION_PUBLIC_DATABASE_ID", "NOTION_PUBLIC_LANDING_ID",
            )
        )
        token = env["NOTION_PUBLIC_WRITE_TOKEN"]
        SEED["require"](token and len({source, database, landing}) == 3)
        notion = client("https://api.notion.com/v1", token)
        github = client("https://api.github.com")
        approved_gets = {
            "/pages/" + landing: "landing",
            "/databases/" + database: "database",
            "/data_sources/" + source: "schema",
        }
        approved_repositories = {"/repos/" + SEED["OWNER"] + "/" + row["name"] for row in rows}
        query = "/data_sources/" + source + "/query"
        query_calls = 0

        def read_notion(method, path, body=None):
            nonlocal stage, query_calls
            if method == "GET" and body is None and path in approved_gets:
                stage = approved_gets[path]
                return notion(method, path)
            if method == "POST" and path == query and body == {"page_size": 26, "archive_status": "all"}:
                query_calls += 1
                stage = "initial_inventory" if query_calls == 1 else "precreate_inventory"
                return notion(method, path, body)
            if method == "POST" and path == "/pages":
                if (query_calls != 3 or not isinstance(body, dict)
                        or body.get("parent") != {"type": "data_source_id", "data_source_id": source}):
                    raise RuntimeError("unrecognized create boundary")
                raise ReadyToWrite
            raise RuntimeError("request disallowed by diagnostic")

        def read_github(method, path):
            nonlocal stage
            stage = "github_public_identity"
            if method != "GET" or path not in approved_repositories:
                raise RuntimeError("request disallowed by diagnostic")
            return github(method, path)

        SEED["seed"](read_notion, read_github, source, database, landing, rows, forks)
        return 1, "BLOCKED stage=diagnostic_finish category=unexpected"
    except ReadyToWrite:
        return 0, f"READY readonly=true eligible={len(rows)} writes=0"
    except Exception as error:
        return 1, report_error(stage, error)


def inspect_draft(env, client=SEED["client"]):
    """Check the target from reviewed default main, with no EP or write step.

    Query is Notion's read operation even though its HTTP verb is POST.
    Every other method/path is denied before the transport sees it.
    """
    stage = "guard"
    try:
        sha = env.get("GITHUB_SHA", "")
        SEED["require"](re.fullmatch(r"[a-f0-9]{40}", sha))
        SEED["require"](all(env.get(k) == v for k, v in {
            "GITHUB_WORKFLOW_SHA": sha, "GITHUB_REPOSITORY": SEED["REPO"],
            "GITHUB_ACTOR_ID": "7198776", "GITHUB_REF": "refs/heads/main",
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ATTEMPT": "1",
            "OX0_NOTION_DRAFT_CHECK_ON": "true",
        }.items()))
        stage = "connection_config"
        source, database, landing = (
            SEED["uuid_text"](env[k]) for k in (
                "NOTION_PUBLIC_SOURCE_ID", "NOTION_PUBLIC_DATABASE_ID", "NOTION_PUBLIC_LANDING_ID",
            )
        )
        token = env["NOTION_PUBLIC_WRITE_TOKEN"]
        SEED["require"](token and len({source, database, landing}) == 3)
        notion = client("https://api.notion.com/v1", token)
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

        SEED["draft_target"](read_only, source, database, landing)
        count = len(SEED["inventory"](read_only, query, source))
        # Existing rows are not classified as owned and are never touched.
        return 0, f"PASS readonly=true draft=true rows={count} writes=0"
    except Exception as error:
        return 1, report_error(stage, error)


if __name__ == "__main__":
    if sys.argv[1:] == ["--target-only"]:
        status, message = inspect_draft(os.environ)
    else:
        status, message = diagnose(sys.argv[1:], os.environ)
    print(message, file=sys.stderr if status else sys.stdout)
    sys.exit(status)
