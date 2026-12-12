"""Build a fresh public snapshot and static HTML preview. No publication."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import escape
import argparse
import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from urllib.parse import unquote
import xml.etree.ElementTree as ET

import advanced_curation as ac
import contribution_source as contributions
import portfolio_source as portfolio
import publication_source as publications
import public_source as publics
import repository_source as repositories
import curation_core as core
import github_source as gh
import curation_rank as ranking
import focus_curation as fc
import validate_site as vs

ROOT = core.ROOT
TEMPLATE = ROOT / "templates" / "index.html"
SCHEMA = 1
SECTIONS = ("focus", "featured", "latest", "notable")
SECTION_ERRORS = (core.CollectionError, ET.ParseError) + core.DATA_ERRORS


def snapshot_policy(p):
    cfg = p["snapshot"]
    core.need(set(cfg) == {"state_max_age_days", "render_max_age_hours"} and
            all(core.positive(v) for v in cfg.values()), "invalid snapshot policy")
    return cfg


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def catalogue(p):
    return {row["id"]: row for row in p["projects"] if row["role"] == "product"}


def plain(value, p, *, section="publications"):
    limit = p["advanced"][section]["max_title_chars"]
    core.need(publics.editorial_text_allowed(value, limit),
            "invalid public display text")
    return value


def display_title(value, host):
    # Source behavior follows the configured origin, not its display name.
    # Quartz publishes slugs as RSS titles. Preserve words without invention.
    if host in {"ek.ox0.uk", "r2a.ox0.uk"} and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)+", value):
        words = value.replace("-", " ")
        return words[0].upper() + words[1:]
    return value


def project_card(p, identity, section):
    row = catalogue(p).get(identity)
    core.need(row and row[section], "project is not eligible for section")
    return {"id": identity, "name": plain(row["display_name"], p),
            "description": plain(row["description"], p),
            "url": "https://github.com/" + p["owner"] + "/" + row["name"]}


def focus_cards(p, ranked, selection):
    by_id = {row["family"]: row for row in ranked}
    result = []
    for identity in selection["selected"]:
        row = by_id[identity]
        core.need(core.positive(row["completed"]) and core.positive(row["active_days"]),
                "invalid completed activity evidence")
        result.append({**project_card(p, identity, "focus"),
                       "completed": row["completed"], "active_days": row["active_days"]})
    return result


def featured_cards(p, rows):
    result = []
    for row in rows:
        channels = []
        if row["stable_release"]:
            channels.append("GitHub Release")
        if row.get("marketplace"):
            channels.append("JetBrains Marketplace")
        result.append({**project_card(p, row["id"], "featured"),
                       "channels": channels})
    return result


def latest_cards(p, rows):
    sources = {source["name"]: source["host"] for source in p["advanced"]["publications"]["sources"]}
    return [{"source": row["source"], "title": display_title(row["title"], sources[row["source"]]),
             "url": row["url"], "language": row["language"],
             "published": row["published"], "date_source": row["date_source"],
             "url_evidence": row["url_evidence"]} for row in rows]


def notable_cards(rows):
    return [{"repo": row["repo"], "number": row["number"], "kind": row["kind"],
             "title": row["title"], "url": row["url"],
             "created": row["created"], "outcome_at": row.get("outcome_at"),
             "fix_url": (row.get("fix") or {}).get("fix_url")} for row in rows]


def content_digest(sections, unavailable=(), partial_latest=()):
    if partial_latest:
        return digest({"sections": sections, "unavailable": list(unavailable),
                       "partial_latest": list(partial_latest)})
    return digest({"sections": sections, "unavailable": list(unavailable)}) if unavailable else digest(sections)


def incomplete(snapshot):
    return bool(snapshot.get("unavailable") or snapshot.get("partial_latest"))


def recheck_projects(api, p, families, featured, focus_coverage=None):
    """Confirm selected project identities/eligibility at the end of collection."""
    families = set(families)
    selected = {row["id"] for row in featured}
    for row in p["projects"]:
        if row["id"] in selected or (row["focus"] and row["family"] in families):
            state = fc.metadata(api, p, row)
            if row["id"] in selected or row["role"] == "product" or focus_coverage is None:
                if not state[0]:
                    raise core.VisibilityError("selected project no longer eligible")
            if focus_coverage is not None and row["focus"] and row["family"] in families:
                initial = focus_coverage.get(str(row["id"]))
                if (not isinstance(initial, dict) or type(initial.get("eligible")) is not bool or
                        state != (initial["eligible"], initial.get("default_branch"))):
                    raise core.VisibilityError("selected Focus member eligibility changed")


def collect(p, api, client, now, previous=None, *, isolate=False):
    # Preview is strict; production can emit only fully collected fresh sections.
    sections = {name: [] for name in SECTIONS}
    coverage, errors = {}, {}
    release_evidence = repositories.ReleaseEvidence(api)
    selection = {"selected": [], "challenge": None, "date": now.date().isoformat()}

    def attempt(name, operation):
        nonlocal selection
        try:
            operation()
            validate_section(p, name, sections[name], now, selection)
        except SECTION_ERRORS as exc:
            # A section is complete only after projection AND validation.
            # Unexpected data-shape/decoder errors are unavailable, not empty
            # success; strict preview still raises, and degraded CI still fails.
            if not isolate:
                raise
            errors[name] = exc
            sections[name] = []
            coverage.pop(name, None)
            if name == "focus":
                # Do not share observations from an incomplete Focus section.
                release_evidence.clear()
                selection = {"selected": [], "challenge": None, "date": now.date().isoformat()}

    def focus():
        nonlocal selection
        eligible, events, report = fc.collect(api, p, now, release_evidence)
        ranked = ranking.focus_rank(p, eligible, events, now)
        chosen = ranking.focus_select(p, ranked, now, previous)
        cards = focus_cards(p, ranked, chosen)
        selection, sections["focus"], coverage["focus"] = chosen, cards, report

    def featured():
        rows = portfolio.collect_featured(api, p, now, selection["selected"], client, release_evidence)
        sections["featured"] = featured_cards(p, rows)

    def latest():
        def validate_origin(rows):
            validate_section(p, "latest", latest_cards(p, rows), now, selection)

        rows, report = publications.collect_latest(client, p, now, api, isolate, validate_origin)
        sections["latest"], coverage["latest"] = latest_cards(p, rows), report

    def notable():
        rows, report = contributions.collect_impact(api, p, now)
        sections["notable"], coverage["notable"] = notable_cards(rows), report

    attempt("focus", focus)
    attempt("featured", featured)
    attempt("latest", latest)
    attempt("notable", notable)

    # All selected projects share a visibility boundary. Recheck after every
    # collector, even when collection succeeded; strict previews fail closed.
    project_names = ("focus", "featured")
    failure = next((errors[name] for name in project_names
                    if isinstance(errors.get(name), core.VisibilityError)), None)
    if failure is None:
        try:
            recheck_projects(api, p, selection["selected"], sections["featured"], coverage.get("focus"))
        except SECTION_ERRORS:
            # Unconfirmed final eligibility is a visibility failure, so stale
            # retained project evidence cannot bypass the final gate either.
            failure = core.VisibilityError("final selected project eligibility not confirmed")
    if failure is not None:
        if not isolate:
            raise failure
        for name in project_names:
            errors[name] = failure

    unavailable = [name for name in SECTIONS if name in errors]
    if unavailable:
        for name in unavailable:
            sections[name] = []
            coverage.pop(name, None)
            print("CURATION_SECTION_ERROR=" + name + ":" + type(errors[name]).__name__)
        if "focus" in errors:
            selection = {"selected": [], "challenge": None, "date": now.date().isoformat()}
        if len(unavailable) == len(SECTIONS):
            # Existing all-source failure policy decides retention or safe shell.
            if any(isinstance(exc, core.VisibilityError) for exc in errors.values()):
                raise core.VisibilityError("section visibility not confirmed")
            raise core.CollectionError("no section completed")
    partial_latest = [
        source["name"] for source in p["advanced"]["publications"]["sources"]
        if coverage.get("latest", {}).get(source["name"], {}).get("status") == "unavailable"
    ]
    if partial_latest:
        core.need(isolate, "strict preview requires every publication source")
        for name in partial_latest:
            print("CURATION_PUBLICATION_SOURCE_UNAVAILABLE=" +
                  name.encode("ascii", errors="backslashreplace").decode("ascii"))
    snapshot = {"schema": SCHEMA, "policy_sha256": digest(p), "as_of": now.isoformat(),
                "selection": selection, "sections": sections,
                "content_sha256": content_digest(sections, unavailable, partial_latest)}
    if unavailable:
        snapshot["unavailable"] = unavailable
    if partial_latest:
        snapshot["partial_latest"] = partial_latest
    validate_snapshot(p, snapshot, now)
    return snapshot, coverage


def keys(row, expected):
    core.need(isinstance(row, dict) and set(row) == set(expected.split()),
            "unexpected snapshot fields")


def validate_selection(p, selection, now):
    keys(selection, "selected challenge date")
    ids = selection["selected"]
    allowed = {i for i, row in catalogue(p).items() if row["focus"]}
    core.need(isinstance(ids, list) and all(type(x) is int and x in allowed for x in ids)
            and len(set(ids)) == len(ids) <= p["focus"]["slots"], "invalid selection IDs")
    date = selection["date"]
    core.need(isinstance(date, str) and date == now.date().isoformat(), "invalid selection date")
    challenge = selection["challenge"]
    if challenge is not None:
        keys(challenge, "challenger incumbent count")
        core.need(len(ids) == p["focus"]["slots"] and
                type(challenge["challenger"]) is int and challenge["challenger"] in allowed - set(ids)
                and type(challenge["incumbent"]) is int and challenge["incumbent"] in ids
                and core.positive(challenge["count"]) and challenge["count"] < p["focus"]["confirm_days"],
                "invalid challenger")


def validate_section(p, section, rows, stamp, selection):
    limits = {"focus": p["focus"]["slots"], "featured": p["advanced"]["portfolio"]["slots"],
              "latest": p["advanced"]["publications"]["max_items"],
              "notable": sum(p["advanced"]["impact"][k] for k in ("report_slots", "outcome_slots"))}
    core.need(isinstance(rows, list) and len(rows) <= limits[section], "section size invalid")
    seen = set()
    for row in rows:
        core.need(isinstance(row, dict) and isinstance(row.get("url"), str) and
                row["url"] not in seen, "invalid or duplicate card")
        seen.add(row["url"])
    # Same operations-host policy as the final Site parser; check serialized
    # card text and decoded navigation attributes before committing the section.
    for row in rows:
        for value in row.values():
            if isinstance(value, str):
                core.need(vs.public_text_allowed(value), "operations host in public card")
                core.need(vs.public_characters_allowed(value), "invalid public display text")
        for key in ("url", "fix_url"):
            if isinstance(row.get(key), str):
                core.need(vs.public_text_allowed(unquote(row[key])), "operations host in public card URL")
    if section in ("focus", "featured"):
        for row in rows:
            keys(row, "id name description url " + ("completed active_days" if section == "focus" else "channels"))
            core.need(type(row["id"]) is int, "invalid project ID")
            expected = project_card(p, row["id"], section)
            core.need(all(row[k] == v for k, v in expected.items()), "project projection mismatch")
            if section == "focus":
                core.need(core.positive(row["completed"]) and core.positive(row["active_days"]) and
                        row["active_days"] <= p["focus"]["lookback_days"] + 1 and
                        row["active_days"] <= row["completed"], "invalid focus counts")
            else:
                core.need(row["channels"] in (["GitHub Release"], ["JetBrains Marketplace"],
                                            ["GitHub Release", "JetBrains Marketplace"]), "invalid channel")
                if "JetBrains Marketplace" in row["channels"]:
                    core.need(catalogue(p)[row["id"]].get("marketplace_id"), "unconfigured channel")
    if section == "focus":
        validate_selection(p, selection, stamp)
        core.need([r["id"] for r in rows] == selection["selected"],
                "focus selection mismatch")
    if section == "latest":
        sources = {row["name"]: row for row in p["advanced"]["publications"]["sources"]}
        used = set()
        for row in rows:
            keys(row, "source title url language published date_source url_evidence")
            source = sources.get(row["source"])
            core.need(source and row["source"] not in used and publics.public_url(row["url"], source["host"]),
                    "invalid publication source")
            core.need(publications.date_authority_allowed(source), "invalid publication date authority")
            used.add(row["source"])
            plain(row["source"], p)
            plain(row["title"], p)
            core.need(publics.publication_language(row["language"], source["allowed_languages"]),
                    "invalid publication language")
            core.need(row["url_evidence"] == "canonical" or (
                    source["url_authority"] == "canonical_or_og_sitemap" and
                    row["url_evidence"] == "og_url_and_public_sitemap"), "invalid URL evidence")
            if row["published"] is None:
                core.need(source["date_authority"] == "page_or_feed_order" and
                        row["date_source"] == "feed_order_only", "unverified date policy")
            else:
                core.need(core.utc(row["published"]) <= stamp and
                        (row["date_source"] == "page_publication_metadata" or
                         (source["date_authority"] == "feed" and
                          row["date_source"] == "publisher_rss_pubdate")), "invalid publication date")
    if section == "notable":
        repos, outcomes, reports = set(), 0, 0
        for row in rows:
            keys(row, "repo number kind title url created outcome_at fix_url")
            repo = row["repo"]
            core.need(isinstance(repo, str) and repositories.REPO.fullmatch(repo) and
                    all(x not in {".", ".."} for x in repo.split("/")) and
                    repo.split("/")[0].casefold() != p["owner"].casefold() and
                    repo.casefold() not in repos and core.positive(row["number"]),
                    "invalid upstream identity")
            repos.add(repo.casefold())
            plain(row["title"], p, section="impact")
            kind = row["kind"]
            core.need(kind in {"report", "upstream_fix", "merged_pr"}, "invalid contribution kind")
            base = "https://github.com/" + repo
            core.need(row["url"] == base + ("/pull/" if kind == "merged_pr" else "/issues/") +
                    str(row["number"]), "invalid upstream URL")
            created = core.utc(row["created"])
            core.need(created <= stamp, "future contribution")
            if kind == "report":
                reports += 1
                core.need(row["fix_url"] is None and row["outcome_at"] is None, "invalid report outcome")
            else:
                outcomes += 1
                core.need(created <= core.utc(row["outcome_at"]) <= stamp, "invalid outcome date")
                if kind == "upstream_fix":
                    core.need(isinstance(row["fix_url"], str) and
                            re.fullmatch(re.escape(base) + r"/pull/[1-9][0-9]*", row["fix_url"]),
                            "invalid upstream fix link")
                else:
                    core.need(row["fix_url"] is None, "invalid authored PR fix link")
        impact = p["advanced"]["impact"]
        core.need(outcomes <= impact["outcome_slots"] and reports <= impact["report_slots"],
                "contribution slot mismatch")


def validate_snapshot(p, snapshot, now):
    snapshot_policy(p)
    keys(snapshot, "schema policy_sha256 as_of selection sections content_sha256" +
         (" unavailable" if "unavailable" in snapshot else "") +
         (" partial_latest" if "partial_latest" in snapshot else ""))
    core.need(type(snapshot["schema"]) is int and snapshot["schema"] == SCHEMA and
            snapshot["policy_sha256"] == digest(p), "snapshot schema or policy mismatch")
    stamp = core.utc(snapshot["as_of"])
    core.need(stamp <= now, "future snapshot")
    validate_selection(p, snapshot["selection"], stamp)
    sections = snapshot["sections"]
    keys(sections, "focus featured latest notable")
    unavailable = snapshot.get("unavailable", [])
    core.need(isinstance(unavailable, list) and unavailable == [name for name in SECTIONS if name in unavailable]
            and ("unavailable" not in snapshot or 0 < len(unavailable) < len(SECTIONS))
            and all(sections[name] == [] for name in unavailable), "invalid unavailable sections")
    if "focus" in unavailable:
        core.need(snapshot["selection"]["challenge"] is None, "unavailable focus challenge")
    for section in SECTIONS:
        validate_section(p, section, sections[section], stamp, snapshot["selection"])
    partial = snapshot.get("partial_latest", [])
    names = [source["name"] for source in p["advanced"]["publications"]["sources"]]
    core.need(isinstance(partial, list) and partial == [name for name in names if name in partial]
            and ("partial_latest" not in snapshot or 0 < len(partial) < len(names))
            and (not partial or "latest" not in unavailable)
            and all(row["source"] not in partial for row in sections["latest"]),
            "invalid unavailable publication sources")
    core.need(snapshot["content_sha256"] == content_digest(sections, unavailable, partial),
            "snapshot content digest mismatch")


def previous_selection(p, previous, now):
    if previous is None:
        return None
    # A different schema/policy deliberately resets selection state. Never use
    # previous data as publication authority or use old rows as fresh evidence.
    core.need(isinstance(previous, dict), "invalid previous snapshot")
    if type(previous.get("schema")) is not int:
        raise core.CollectionError("invalid previous snapshot schema")
    if previous["schema"] != SCHEMA or previous.get("policy_sha256") != digest(p):
        return None
    validate_snapshot(p, previous, now)
    if incomplete(previous):
        return None
    if now - core.utc(previous["as_of"]) > timedelta(days=p["snapshot"]["state_max_age_days"]):
        return None
    return previous["selection"]


def e(value):
    return escape(str(value), quote=True)


def empty():
    return '<p class="curation-empty">No qualifying public items at the latest refresh.</p>'


def unavailable_message():
    return '<p class="curation-empty">Automatic updates are temporarily unavailable.</p>'


def render(p, snapshot, now, template):
    validate_snapshot(p, snapshot, now)
    core.need(now - core.utc(snapshot["as_of"]) <= timedelta(hours=p["snapshot"]["render_max_age_hours"]),
            "snapshot too old to render")
    sections = snapshot["sections"]
    blocks = {k: [] for k in SECTIONS}
    for row in sections["focus"]:
        activity = "activity" if row["completed"] == 1 else "activities"
        day = "day" if row["active_days"] == 1 else "days"
        blocks["focus"].append(
            f'<a class="feature-card" href="{e(row["url"])}"><div class="card-icon" aria-hidden="true">◇</div>'
            f'<div><h3>{e(row["name"])}</h3> <p>{e(row["description"])}</p> '
            f'<div class="tags"><span>{row["completed"]} completed {activity}</span>'
            f'<span>{row["active_days"]} active {day}</span></div></div>'
            '<span class="arrow" aria-hidden="true">→</span></a>')
    for row in sections["featured"]:
        tags = "".join(f"<span>{e(channel)}</span>" for channel in row["channels"])
        blocks["featured"].append(
            f'<a class="project-card" href="{e(row["url"])}"><h3>{e(row["name"])} '
            f'<small aria-hidden="true">↗</small></h3> <p>{e(row["description"])}</p> '
            f'<div class="tags">{tags}</div></a>')
    sources = {source["name"]: source["host"] for source in p["advanced"]["publications"]["sources"]}
    for row in sections["latest"]:
        details = []
        if row["language"].lower().split("-")[0] == "ko":
            details.append("Article in Korean")
        if row["published"]:
            details.append(core.utc(row["published"]).date().isoformat())
        icon = {"ek.ox0.uk": "▱", "r2a.ox0.uk": "△", "blog.ox0.uk": "✎"}.get(sources[row["source"]], "•")
        blocks["latest"].append(
            f'<a class="update-item" href="{e(row["url"])}"><span class="update-icon" aria-hidden="true">{icon}</span>'
            f'<span><small>{e(row["source"])}</small> <strong>{e(row["title"])}</strong> '
            + (f'<em>{e(" · ".join(details))}</em>' if details else "") + "</span></a>")
    if snapshot.get("partial_latest"):
        if not blocks["latest"]:
            blocks["latest"].append('<p class="curation-empty">No qualifying public items from available sources.</p>')
        names = ", ".join(snapshot["partial_latest"])
        blocks["latest"].append('<p class="curation-empty">Updates temporarily unavailable: ' +
                                e(names) + '.</p>')
    labels = {"report": "Technical report", "upstream_fix": "Verified upstream fix",
              "merged_pr": "Merged contribution"}
    for row in sections["notable"]:
        # Separate anchor for fix; never nest interactive links.
        date = core.utc(row["outcome_at"] or row["created"]).date().isoformat()
        fix = (f'<a class="text-link" href="{e(row["fix_url"])}">View upstream fix ↗</a>'
               if row["fix_url"] else "")
        blocks["notable"].append(
            '<article class="update-item"><span class="update-icon" aria-hidden="true">◇</span><div>'
            f'<small>{labels[row["kind"]]} · {e(row["repo"])}</small> '
            f'<a href="{e(row["url"])}"><strong>{e(row["title"])}</strong></a> '
            f'<em>{date}</em>{fix}</div></article>')
    for section in SECTIONS:
        marker = "<!-- CURATION:" + section.upper() + " -->"
        core.need(template.count(marker) == 1, "template marker mismatch")
        fallback = unavailable_message() if section in snapshot.get("unavailable", []) else empty()
        template = template.replace(marker, "\n            ".join(blocks[section]) or fallback)
    core.need("<!-- CURATION:" not in template, "unexpected template marker")
    parser = vs.Site()
    parser.feed(template)
    parser.close()
    vs.require(parser.canonicals == [vs.CANONICAL] and parser.stylesheets == ["./styles.css"]
               and parser.h1 == 1 and parser.main == 1 and parser.links >= vs.REQUIRED_LINKS
               and all(x[1:] in parser.ids for x in parser.links if x.startswith("#")),
               "rendered site contract")
    vs.check_public_text("".join(parser.text), "rendered HTML text")
    core.need(vs.public_characters_allowed(template) and
            vs.public_display_allowed("".join(parser.text)), "non-English or invalid site text")
    return template


class PreviewCommitError(core.CollectionError):
    """Local output conflict or unsupported atomic commit; never source failure."""


def require_new_destination(target):
    try:
        if target.exists() or target.is_symlink():
            raise PreviewCommitError("preview destination already exists")
    except OSError as exc:
        raise PreviewCommitError("local destination check failed") from exc


def commit_directory(source, target):
    """Atomically move a sibling directory without replacing any destination."""
    # POSIX rename alone replaces an existing empty directory. The named
    # constants below are the OS ABI flags, not configurable policy.
    try:
        if os.name == "nt":
            source.rename(target)  # Windows rename fails if destination exists.
            return
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform.startswith("linux"):
            at_fdcwd, rename_noreplace = -100, 1
            rename = libc.renameat2
            rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                               ctypes.c_char_p, ctypes.c_uint)
            args = (at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(target), rename_noreplace)
        elif sys.platform == "darwin":
            rename_excl = 4
            rename = libc.renamex_np
            rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
            args = (os.fsencode(source), os.fsencode(target), rename_excl)
        else:
            raise PreviewCommitError("atomic no-replace directory commit unsupported")
        rename.restype = ctypes.c_int
        if rename(*args) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
    except (OSError, AttributeError) as exc:
        raise PreviewCommitError("atomic no-replace directory commit failed") from exc


@contextmanager
def staged_directory(target):
    """Build privately; commit only on successful exit, clean up on failure."""
    require_new_destination(target)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".curation-", dir=target.parent))
        try:
            yield tmp
            commit_directory(tmp, target)
        except BaseException:
            if tmp.exists():
                shutil.rmtree(tmp)
            raise
    except OSError as exc:
        raise PreviewCommitError("local output staging failed") from exc


def require_live_readable(p, public):
    limit = p["publication"]["max_live_file_bytes"]
    try:
        if not core.positive(limit) or any((public / name).stat().st_size > limit for name in vs.PUBLIC):
            raise PreviewCommitError("public artifact exceeds live verification size cap")
    except OSError as exc:
        raise PreviewCommitError("local public artifact size check failed") from exc


def build(p, api, client, now, target, previous=None, *, isolate=False, before_commit=None):
    require_new_destination(target)
    snapshot_policy(p)
    state = previous_selection(p, previous, now)
    snapshot, coverage = collect(p, api, client, now, state, isolate=isolate)
    try:
        html = render(p, snapshot, now, TEMPLATE.read_text(encoding="utf-8"))
    except (SystemExit, OSError, core.CollectionError, ET.ParseError) + core.DATA_ERRORS as exc:
        raise PreviewCommitError("local template/render validation failed") from exc
    # Build into a sibling temporary directory; publish the preview only after
    # the selected sections and their explicit failure status validate. Never modify
    # the source tree or previous output.
    with staged_directory(target) as tmp:
        public = tmp / "public"
        public.mkdir()
        (public / "index.html").write_bytes(html.encode("utf-8"))
        for name in vs.PUBLIC:
            if name != "index.html":
                shutil.copyfile(ROOT / name, public / name)
        try:
            core.need({path.name for path in public.iterdir()} == set(vs.PUBLIC),
                    "unexpected preview files")
            vs.validate(public)
        except (SystemExit, core.CollectionError, ET.ParseError) + core.DATA_ERRORS as exc:
            raise PreviewCommitError("local staged artifact validation failed") from exc
        require_live_readable(p, public)
        snapshot_bytes = (json.dumps(snapshot, indent=2, sort_keys=True,
                                     ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8")
        if len(snapshot_bytes) > p["publication"]["max_state_bytes"]:
            raise PreviewCommitError("snapshot state size exceeded")
        (tmp / "snapshot.json").write_bytes(snapshot_bytes)
        (tmp / "coverage.json").write_text(json.dumps(coverage, indent=2, sort_keys=True,
                                      ensure_ascii=True, allow_nan=False) + "\n", encoding="utf-8")
        if before_commit is not None:
            before_commit(snapshot, public)
    return snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    p = ac.load()
    now = datetime.now(timezone.utc)
    previous = (core.decode_json(
        core.read_bounded_file(args.previous, p["publication"]["max_state_bytes"], "previous snapshot"),
        "previous snapshot") if args.previous else None)
    snapshot = build(p, gh.GitHub(p, os.getenv("GITHUB_TOKEN")), publics.FeedClient(p), now,
                     args.output, previous)
    print("CURATION_PREVIEW_SHA256=" + snapshot["content_sha256"])


if __name__ == "__main__":
    main()
