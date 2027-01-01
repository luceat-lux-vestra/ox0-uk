"""Bounded, anonymous GitHub metadata for successful main seed provenance."""

from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import re
from urllib.parse import urlencode

WORKFLOW = ".github/workflows/static-tools-cache-seed.yml"
WORKFLOW_FILE = "static-tools-cache-seed.yml"
RUN_LIMIT = 4
ARTIFACT_LIMIT = 2
MAX_METADATA = 512 * 1024
MAX_RAW_ARCHIVE = 128 * 1024 * 1024
SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
DIGEST = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
KEY = re.compile(r"static-tools-v7-[A-Za-z0-9._-]{1,160}", re.ASCII)
REPOSITORY = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", re.ASCII
)


class Unavailable(ValueError):
    """No trustworthy warm input; use the ordinary fresh install."""


def positive(value):
    return type(value) is int and value > 0


def fields_match(row, expected):
    return isinstance(row, dict) and all(
        row.get(key) == value for key, value in expected.items()
    )


def bundle_name(key, attempt):
    if not KEY.fullmatch(key) or not positive(attempt):
        raise Unavailable("invalid exact artifact identity")
    return f"{key}-a{attempt}"


def api_base():
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not REPOSITORY.fullmatch(repo):
        raise Unavailable("invalid repository identity")
    return f"/repos/{repo}/actions"


def github_json(path):
    connection = http.client.HTTPSConnection("api.github.com", timeout=6)
    try:
        connection.request(
            "GET",
            api_base() + path,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "ox0-static-tool-artifact",
            },
        )
        response = connection.getresponse()
        if response.status != 200:
            raise Unavailable(f"GitHub metadata HTTP {response.status}")
        raw = response.read(MAX_METADATA + 1)
        if len(raw) > MAX_METADATA:
            raise Unavailable("metadata response too large")
        return json.loads(raw)
    finally:
        connection.close()


def page(payload, field, limit):
    if not isinstance(payload, dict):
        raise Unavailable("invalid metadata response")
    count = payload.get("total_count")
    rows = payload.get(field)
    if type(count) is not int or count < 0 or not isinstance(rows, list):
        raise Unavailable("invalid metadata page")
    if len(rows) != min(count, limit):
        raise Unavailable("incomplete metadata page")
    if any(not isinstance(row, dict) or not positive(row.get("id")) for row in rows):
        raise Unavailable("invalid metadata ID")
    if len({row["id"] for row in rows}) != len(rows):
        raise Unavailable("duplicate metadata ID")
    return rows


def main_run(row, repo_id):
    expected = {
        "path": WORKFLOW,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
    }
    if not fields_match(row, expected):
        raise Unavailable("not a successful protected-main seed run")
    if not all(
        fields_match(row.get(name), {"id": repo_id})
        for name in ("repository", "head_repository")
    ):
        raise Unavailable("seed repository mismatch")
    if not all(
        positive(row.get(name)) for name in ("id", "workflow_id", "run_attempt")
    ):
        raise Unavailable("invalid seed run identity")
    if not isinstance(row.get("head_sha"), str) or not SHA.fullmatch(row["head_sha"]):
        raise Unavailable("invalid seed revision")
    return {
        name: row[name] for name in ("id", "workflow_id", "run_attempt", "head_sha")
    }


def expiry_valid(value):
    if not isinstance(value, str):
        return False
    expires = dt.datetime.fromisoformat(value)
    return expires.tzinfo is not None and expires > dt.datetime.now(dt.UTC)


def artifact_proof(row, run, repo_id, name):
    bound_run = {
        "id": run["id"],
        "repository_id": repo_id,
        "head_repository_id": repo_id,
        "head_branch": "main",
        "head_sha": run["head_sha"],
    }
    if not fields_match(row, {"name": name, "expired": False}):
        raise Unavailable("artifact name or expiration mismatch")
    if row["expired"] is not False or not expiry_valid(row.get("expires_at")):
        raise Unavailable("artifact expired")
    if not fields_match(row.get("workflow_run"), bound_run):
        raise Unavailable("artifact not from qualified seed revision")
    size = row.get("size_in_bytes")
    digest = row.get("digest")
    if not positive(row.get("id")) or not positive(size) or size > MAX_RAW_ARCHIVE:
        raise Unavailable("invalid artifact size or identity")
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise Unavailable("missing immutable artifact digest")
    return {
        "run": run,
        "artifact_id": row["id"],
        "name": name,
        "digest": digest,
        "size": size,
        "repo_id": repo_id,
    }


def discover(key, repo_id, current_run, get=github_json):
    query = urlencode(
        {"branch": "main", "event": "push", "status": "success", "per_page": RUN_LIMIT}
    )
    runs = page(
        get(f"/workflows/{WORKFLOW_FILE}/runs?{query}"), "workflow_runs", RUN_LIMIT
    )
    verified = [main_run(row, repo_id) for row in runs]
    if len({row["workflow_id"] for row in verified}) > 1:
        raise Unavailable("inconsistent workflow identity")
    for run in verified:
        if run["id"] == current_run:
            continue
        name = bundle_name(key, run["run_attempt"])
        query = urlencode({"name": name, "per_page": ARTIFACT_LIMIT})
        artifacts = page(
            get(f"/runs/{run['id']}/artifacts?{query}"), "artifacts", ARTIFACT_LIMIT
        )
        if not artifacts:
            continue
        if len(artifacts) != 1:
            raise Unavailable("ambiguous exact artifact name")
        return artifact_proof(artifacts[0], run, repo_id, name)
    raise Unavailable("no exact qualified artifact in bounded recent main runs")


def confirm(proof, key, get=github_json):
    # A rerun between selection and download must not make a previous attempt
    # appear to qualify newly uploaded artifact bytes. Recheck exact run and ID.
    if not isinstance(proof, dict) or not isinstance(proof.get("run"), dict):
        raise Unavailable("invalid local provenance receipt")
    if not all(
        positive(value)
        for value in (
            proof.get("repo_id"),
            proof.get("artifact_id"),
            proof["run"].get("id"),
        )
    ):
        raise Unavailable("invalid local provenance identity")
    if proof.get("name") != bundle_name(key, proof["run"].get("run_attempt")):
        raise Unavailable("local receipt exact key/attempt mismatch")
    run = main_run(get(f"/runs/{proof['run']['id']}"), proof["repo_id"])
    if run != proof["run"]:
        raise Unavailable("seed run changed while downloading")
    artifact = get(f"/artifacts/{proof['artifact_id']}")
    if artifact_proof(artifact, run, proof["repo_id"], proof["name"]) != proof:
        raise Unavailable("artifact metadata changed while downloading")
