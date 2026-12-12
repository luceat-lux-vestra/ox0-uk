"""Main-only publication decision. Cache is observation state, never publication authority."""
import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import time
import tempfile
import xml.etree.ElementTree as ET

import advanced_curation as ac
import contribution_source as contributions
import portfolio_source as portfolio
import publication_source as publications
import public_source as publics
import repository_source as repositories
import curation_preview as cp
import curation_core as core
import github_source as gh
import curation_rank as ranking
import validate_site as vs


def settings(p):
    cfg = p["publication"]
    core.need(set(cfg) == {"retain_max_age_hours", "max_live_file_bytes",
                        "verification_attempts", "verification_interval_seconds", "max_state_bytes"}
            and all(core.positive(x) for x in cfg.values()), "invalid publication policy")
    return cfg


def manifest(public):
    core.need({x.name for x in public.iterdir()} == set(vs.PUBLIC), "unexpected public files")
    result = {}
    for name in vs.PUBLIC:
        path = public / name
        core.need(path.is_file() and not path.is_symlink(), "invalid public artifact")
        result[name] = sha256(path.read_bytes()).hexdigest()
    return result


def valid_manifest(value):
    return (isinstance(value, dict) and set(value) == set(vs.PUBLIC) and
            all(isinstance(x, str) and re.fullmatch(r"[0-9a-f]{64}", x) for x in value.values()))


def live_matches(p, expected, *, deadline=None):
    core.need(valid_manifest(expected), "invalid public file manifest")
    limit = settings(p)["max_live_file_bytes"]
    timeout = p["collection"]["timeout_seconds"]
    try:
        for name, digest in expected.items():
            remaining = timeout if deadline is None else min(timeout, deadline - time.monotonic())
            if remaining <= 0:
                return False
            data = publics.fetch_live_file(name, limit, remaining)
            if ((deadline is not None and time.monotonic() >= deadline) or
                    sha256(data).hexdigest() != digest):
                return False
    except core.CollectionError:
        return False
    return True


def load_state(p, state_path, now):
    if not state_path.exists():
        return None
    try:
        core.need(state_path.is_file() and not state_path.is_symlink() and
                state_path.stat().st_size <= settings(p)["max_state_bytes"], "invalid cached state")
        state = core.decode_json(
            core.read_bounded_file(state_path, settings(p)["max_state_bytes"], "cached state"),
            "cached state")
        cp.keys(state, "snapshot files")
        core.need(valid_manifest(state["files"]), "invalid cached file manifest")
        if cp.previous_selection(p, state["snapshot"], now) is None:
            return None
        return state
    except (core.CollectionError, OSError) + core.DATA_ERRORS:
        print("CURATION_STATE=discarded_invalid")
        return None


def revalidate_prior(p, api, client, state, now):
    """Conservative retention gate: no previous data is rendered or republished."""
    snapshot = state["snapshot"]
    if now - core.utc(snapshot["as_of"]) > timedelta(hours=settings(p)["retain_max_age_hours"]):
        return False
    # Bind the cached manifest to the validated snapshot and current template.
    # Rendering at its original timestamp is only a hash check, never a publish.
    stamp = core.utc(snapshot["as_of"])
    html = cp.render(p, snapshot, stamp, cp.TEMPLATE.read_text(encoding="utf-8"))
    expected = {"index.html": sha256(html.encode("utf-8")).hexdigest()}
    expected.update({name: sha256((cp.ROOT / name).read_bytes()).hexdigest()
                     for name in vs.PUBLIC if name != "index.html"})
    if expected != state["files"] or not live_matches(p, state["files"]):
        return False
    sections = snapshot["sections"]
    # Share the same selection boundary with fresh collection: all enabled
    # Focus family members and Featured selections, not only overlapping cards.
    families = set(snapshot["selection"]["selected"])
    try:
        cp.recheck_projects(api, p, families, sections["featured"])
    except cp.SECTION_ERRORS:
        return False
    if sections["featured"]:
        current = cp.featured_cards(p, portfolio.collect_featured(api, p, now, families, client))
        if any(row not in current for row in sections["featured"]):
            return False
    # Empty prior Latest is not evidence that origins are healthy.
    rows, _ = publications.collect_latest(client, p, now, api)
    current = cp.latest_cards(p, rows)
    if any(row not in current for row in sections["latest"]):
        return False
    # Recheck exact selected upstream thread identities, title and fix.
    for row in sections["notable"]:
        meta = repositories.repo_meta(api, row["repo"])
        if meta["fork"] or meta["archived"]:
            return False
        route = "pulls" if row["kind"] == "merged_pr" else "issues"
        item = gh.get_object(api, "/repos/" + row["repo"] + "/" + route + "/" + str(row["number"]))
        title = publics.english_title(item.get("title"), p["advanced"]["impact"]["max_title_chars"])
        if (item.get("number") != row["number"] or
                item.get("html_url", "").casefold() != row["url"].casefold() or
                (item.get("user") or {}).get("login") != p["owner"] or
                title != row["title"] or core.utc(item["created_at"]) != core.utc(row["created"])):
            return False
        if row["kind"] == "upstream_fix":
            fix = contributions.verified_fix(api, row["repo"], item, now, p["advanced"]["impact"])
            if (not fix or fix["fix_url"] != row["fix_url"] or
                    core.utc(fix["merged"]) != core.utc(row["outcome_at"])):
                return False
        elif row["kind"] == "merged_pr":
            if item.get("merged") is not True or not item.get("merged_at"):
                return False
            merged = core.utc(item["merged_at"])
            if merged != core.utc(row["outcome_at"]) or not ranking.recent_outcome(
                    merged, now, p["advanced"]["impact"]):
                return False
        else:
            score, _ = ranking.evidence_score(item.get("body"), p["advanced"]["impact"])
            if score < p["advanced"]["impact"]["min_score"]:
                return False
        final = repositories.repo_meta(api, row["repo"], meta["id"])
        if final["fork"] or final["archived"]:
            return False
    # Other collectors may observe a newer repository state. Recheck the
    # entire retained project selection after all source reads, before the
    # last deployed-byte check. Unknown eligibility never permits retention.
    try:
        cp.recheck_projects(api, p, families, sections["featured"])
    except cp.SECTION_ERRORS:
        return False
    return live_matches(p, state["files"])


def safe_shell(p, now, public):
    """Publish no dynamic cards when old public evidence cannot be verified."""
    sections = {name: [] for name in cp.SECTIONS}
    snapshot = {"schema": cp.SCHEMA, "policy_sha256": cp.digest(p), "as_of": now.isoformat(),
                "selection": {"selected": [], "challenge": None, "date": now.date().isoformat()},
                "sections": sections, "content_sha256": cp.digest(sections)}
    html = cp.render(p, snapshot, now, cp.TEMPLATE.read_text(encoding="utf-8"))
    html = html.replace(cp.empty(), cp.unavailable_message())
    public.mkdir(parents=True, exist_ok=False)
    for name in vs.PUBLIC:
        if name == "index.html":
            (public / name).write_bytes(html.encode("utf-8"))
        else:
            shutil.copyfile(cp.ROOT / name, public / name)


def validate_public(public):
    vs.validate(public)


def publication_decision(p, mode, files):
    # Retention already performed both live-byte checks and publishes nothing.
    return {"mode": mode, "deploy": mode != "retained" and not live_matches(p, files),
            "fresh": mode == "fresh", "files": files}


def recover_after_collection_failure(p, api, client, now, target, state, exc):
    print("CURATION_REFRESH_ERROR=" + type(exc).__name__)
    retained = False
    if state is not None and not isinstance(exc, core.VisibilityError):
        try:
            retained = revalidate_prior(p, api, client, state, now)
        except (core.CollectionError, OSError, ET.ParseError, SystemExit) + core.DATA_ERRORS:
            retained = False
    if retained:
        return publication_decision(p, "retained", state["files"])
    with cp.staged_directory(target) as tmp:
        safe_shell(p, now, tmp / "public")
        validate_public(tmp / "public")
        cp.require_live_readable(p, tmp / "public")
    return publication_decision(p, "safe_shell", manifest(target / "public"))


def require_separate_state(target, state_path):
    """Reject overlapping or non-replaceable state destinations before output."""
    try:
        output = target.resolve()
        state_entry = state_path.parent.resolve() / state_path.name
        # The state leaf is replaced, not followed, but may not alias output.
        for candidate in (state_entry, state_path.resolve()):
            if (candidate == output or output in candidate.parents or
                    candidate in output.parents):
                raise cp.PreviewCommitError("state and output paths overlap")
        if state_path.is_dir() or (state_path.exists() and
                                   not state_path.is_file() and not state_path.is_symlink()):
            raise cp.PreviewCommitError("invalid state destination")
        if state_path.parent.is_symlink() or (state_path.parent.exists() and
                                             not state_path.parent.is_dir()):
            raise cp.PreviewCommitError("invalid state parent")
    except cp.PreviewCommitError:
        raise
    except (OSError, RuntimeError) as exc:
        raise cp.PreviewCommitError("local state path validation failed") from exc


def prepare_observation(state_path, data):
    state_path.parent.mkdir(parents=True, exist_ok=True)
    core.need(not state_path.parent.is_symlink(), "invalid state parent")
    fd, name = tempfile.mkstemp(prefix=".state-", dir=state_path.parent)
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data.encode("utf-8"))
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def refresh(p, api, client, now, target, state_path):
    settings(p)
    cp.require_new_destination(target)
    require_separate_state(target, state_path)
    state = load_state(p, state_path, now)
    prepared = {}

    def prepare(snapshot, public):
        # This callback operates only on local staged output, not source evidence.
        try:
            files = manifest(public)
            prepared["files"] = files
            if not cp.incomplete(snapshot):
                require_separate_state(target, state_path)
                data = json.dumps({"snapshot": snapshot, "files": files}, sort_keys=True,
                                  ensure_ascii=True, allow_nan=False) + "\n"
                if len(data.encode("utf-8")) > settings(p)["max_state_bytes"]:
                    raise cp.PreviewCommitError("state size exceeded")
                prepared["state_file"] = prepare_observation(state_path, data)
        except cp.PreviewCommitError:
            raise
        except (core.CollectionError, OSError, SystemExit) + core.DATA_ERRORS as exc:
            raise cp.PreviewCommitError("local publication preparation failed") from exc

    try:
        try:
            snapshot = cp.build(p, api, client, now, target, state["snapshot"] if state else None,
                                isolate=True, before_commit=prepare)
        except cp.PreviewCommitError:
            # Local output failures never enter source-outage fallback.
            raise
        except (core.CollectionError, OSError, ET.ParseError, SystemExit) + core.DATA_ERRORS as exc:
            return recover_after_collection_failure(p, api, client, now, target, state, exc)

        public = target / "public"
        validate_public(public)
        files = manifest(public)
        core.need(files == prepared["files"], "committed artifact changed")
        if cp.incomplete(snapshot):
            # No stale cards are copied into a degraded artifact and no partial
            # observation advances the persisted selection state.
            return publication_decision(p, "degraded", files)
        # State is replaced only after the artifact has been committed and verified.
        os.replace(prepared["state_file"], state_path)
        del prepared["state_file"]
        return publication_decision(p, "fresh", files)
    finally:
        if "state_file" in prepared:
            prepared["state_file"].unlink(missing_ok=True)


def verify(p, files, *, budget_seconds):
    core.need(valid_manifest(files), "invalid verification manifest")
    core.need(core.positive(budget_seconds), "invalid verification deadline")
    cfg = settings(p)
    deadline = time.monotonic() + budget_seconds
    for attempt in range(cfg["verification_attempts"]):
        if time.monotonic() >= deadline:
            break
        if live_matches(p, files, deadline=deadline) and time.monotonic() < deadline:
            print("CURATION_PUBLIC_VERIFICATION=PASS")
            return
        if attempt + 1 < cfg["verification_attempts"]:
            interval = cfg["verification_interval_seconds"]
            if interval >= deadline - time.monotonic():
                break
            time.sleep(interval)
    raise SystemExit("CURATION_PUBLIC_VERIFICATION=FAIL")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("refresh")
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--state", type=Path, required=True)
    verification = sub.add_parser("verify")
    verification.add_argument("--budget-seconds", type=int, required=True)
    args = parser.parse_args()
    p = ac.load()
    if args.command == "verify":
        verify(p, json.loads(os.environ["CURATION_FILE_MANIFEST"]),
               budget_seconds=args.budget_seconds)
        return
    now = datetime.now(timezone.utc)
    decision = refresh(p, gh.GitHub(p, os.getenv("GITHUB_TOKEN")), publics.FeedClient(p),
                       now, args.output, args.state)
    print("CURATION_PUBLICATION=" + json.dumps(decision, sort_keys=True))
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            for key in ("deploy", "fresh"):
                out.write(key + "=" + str(decision[key]).lower() + "\n")
            out.write("mode=" + decision["mode"] + "\n")
            out.write("manifest=" + json.dumps(decision["files"], sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
