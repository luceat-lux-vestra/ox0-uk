"""Offline protocol rehearsal only. No network, credentials, mutations or publication.

Project-plan rehearsals use synthetic snapshots under example-owner only.
They are not the production portfolio admission path: hub_projection.py
owns the reviewed portfolio identity and its public source validation.
Shared pure helpers do not confer source or target authority. This module
does not prove real Notion API integration, visibility or sharing setup.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re

FIELDS = {"Name": "title", "Repository": "url", "Language": "rich_text", "Kind": "select"}
KINDS = ("Original", "Maintained fork")
MAX_ROWS = 25
MAX_AGE = timedelta(minutes=5)
# Deliberately inert synthetic namespace, not a second portfolio owner
# configuration. Do not replace it with the reviewed live portfolio owner.
OWNER = "example-owner"


class Blocked(ValueError):
    pass


def require(ok, reason):
    if not ok:
        raise Blocked(reason)   # aggregate reason only; no private names/IDs


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class PublicRepo:
    id: int
    name: str
    url: str
    language: str | None
    private: bool
    archived: bool
    disabled: bool
    fork: bool

    def fields(self, maintained):
        require(type(self.id) is int and self.id > 0, "invalid public repo ID")
        require(self.private is False and self.archived is False and self.disabled is False,
                "selected repository no longer eligible")
        require(isinstance(self.name, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", self.name),
                "invalid public repo name")
        require(self.url == f"https://github.com/{OWNER}/{self.name}", "noncanonical public URL")
        require(type(self.fork) is bool and (not self.fork or self.id in maintained),
                "unapproved fork")
        require(self.language is None or isinstance(self.language,str), "invalid public language")
        return {"Name": self.name, "Repository": self.url, "Language": self.language or "",
                "Kind": KINDS[1] if self.fork else KINDS[0]}


@dataclass(frozen=True)
class VerifiedSnapshot:
    """Fixture snapshot of a separately verified complete anonymous repo read."""
    captured_at: datetime
    complete: bool
    anonymous: bool
    repo_records: tuple[PublicRepo, ...]


def selected_public_manifest(selected_ids, source, maintained, now):
    require(source.complete is True and source.anonymous is True, "incomplete or authenticated source")
    require(source.captured_at.tzinfo is not None and now.tzinfo is not None
            and timedelta(0) <= now - source.captured_at <= MAX_AGE, "stale source read")
    require(0 < len(selected_ids) <= MAX_ROWS and len(set(selected_ids)) == len(selected_ids),
            "invalid/duplicate selected IDs")
    require(len({r.id for r in source.repo_records}) == len(source.repo_records),
            "ambiguous public inventory")
    by_id = {r.id:r for r in source.repo_records}
    require(set(selected_ids).issubset(by_id), "selected repo missing from anonymous inventory")
    values = {i: by_id[i].fields(maintained) for i in selected_ids}
    require(len({v["Repository"].casefold() for v in values.values()}) == len(values),
            "duplicate canonical public URL")
    return values


@dataclass(frozen=True)
class TargetSnapshot:
    identity_verified: bool
    complete_archive_all: bool
    draft: bool
    schema: dict
    kinds: frozenset
    rows: tuple[tuple[str,dict], ...]    # Notion page ID, exact four fields


def target_validate(target, *, must_be_draft):
    require(target.identity_verified is True and target.complete_archive_all is True,
            "target identity or inventory not verified")
    require(not must_be_draft or target.draft is True, "initial seed requires unpublished draft")
    require(target.schema == FIELDS and target.kinds == frozenset(KINDS),
            "unexpected target schema")
    require(len(target.rows) <= MAX_ROWS and len({i for i,_ in target.rows}) == len(target.rows),
            "incomplete or duplicate target rows")
    require(all(set(v) == set(FIELDS) and all(isinstance(x,str) for x in v.values())
                for _,v in target.rows), "unexpected target row shape")
    require(len({v["Repository"].casefold() for _,v in target.rows}) == len(target.rows),
            "duplicate target canonical URL")


def validate_manifest(manifest):
    require(0 < len(manifest) <= MAX_ROWS, "invalid manifest bound")
    for repo_id, fields in manifest.items():
        require(type(repo_id) is int and repo_id > 0 and set(fields)==set(FIELDS)
                and all(isinstance(v,str) for v in fields.values()), "invalid projected fields")
        name = fields["Name"]
        require(re.fullmatch(r"[A-Za-z0-9_.-]+", name) and
                fields["Repository"] == f"https://github.com/{OWNER}/{name}" and
                fields["Kind"] in KINDS, "noncanonical public manifest")
    require(len({v["Repository"].casefold() for v in manifest.values()})==len(manifest),
            "duplicate canonical manifest URL")


def plan_seed(target, manifest, reviewed_digest):
    target_validate(target, must_be_draft=True)
    require(not target.rows, "nonempty draft; no automatic adoption or replay")
    validate_manifest(manifest)
    require(digest(manifest) == reviewed_digest,
            "stale or changed reviewed manifest")
    return {"create": tuple(manifest.items()), "update": (), "archive": (), "publish": False}


@dataclass(frozen=True)
class Receipt:
    """Private durable ledger only: verified stable repo ID -> returned Notion page ID.
    Persist exact readback digest before advancing. No recovery by guessing a URL.
    """
    page_id: str
    field_digest: str


def plan_recurrence(target, manifest, ledger, *, uncertain_insert=False):
    target_validate(target, must_be_draft=False)
    validate_manifest(manifest)
    require(not uncertain_insert, "interrupted write needs owner reconciliation")
    require(len({x.page_id for x in ledger.values()}) == len(ledger), "ambiguous receipt IDs")
    actual = dict(target.rows)
    require(set(actual) == {r.page_id for r in ledger.values()},
            "unowned/missing row; no automatic adoption or deletion")
    require(set(ledger).issubset(manifest), "formerly listed repository missing/private; suspend public catalog")
    require(len(manifest) <= MAX_ROWS, "catalog growth exceeds bounded run")
    claimed_urls = {}
    for repo_id, r in ledger.items():
        fields = actual[r.page_id]
        require(digest(fields) == r.field_digest, "manual edit or uncertain prior write")
        claimed_urls[fields["Repository"].casefold()] = repo_id
    # The existing owned URL still belongs to its verified stable identity.
    # A rename may be planned, but transferring a claim to a different
    # identity requires separate owner reconciliation, not a create/update.
    for repo_id, fields in manifest.items():
        url = fields["Repository"].casefold()
        require(url not in claimed_urls or claimed_urls[url] == repo_id,
                "canonical URL claims another repository identity")
    updates = tuple((repo_id, ledger[repo_id].page_id, v) for repo_id,v in manifest.items()
                    if repo_id in ledger and digest(v) != ledger[repo_id].field_digest)
    creates = tuple((repo_id,v) for repo_id,v in manifest.items() if repo_id not in ledger)
    return {"create": creates, "update": updates, "archive": (), "publish": False}
