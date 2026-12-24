"""Pure hypothetical reconciliation planner; no scheduler, API or writer.

A v1 seed ledger proves ownership of exactly the initial reviewed rows. This
module never changes that ledger, target, source, sharing or run receipts.
Fresh acquisition/normalization, durable run claims, update permission and
a successor reconciliation ownership ledger are separate activation gates.
"""
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime, time, timedelta, timezone
import re
from urllib.parse import urlsplit

from fake_seed_protocol import (
    CATALOGS, MAX_ROWS, FakePage, Intent, Receipt, is_uuid, is_digest,
    row_intent, validate_plan, validate_property_value,
)
from hub_projection import Blocked, canonical_public_url, digest, require
from notion_response import NormalizedPage, normalize_expected

MAX_HISTORY = 1000
MAX_AGE = timedelta(minutes=5)
SLOT = re.compile(r'calendar:(\d{4}-\d{2}-\d{2})')
DEFAULT_UTC_TIME = time(0, 0, tzinfo=timezone.utc)


@dataclass(frozen=True)
class SeedOwnership:
    """Caller-verified exact v1 ledger snapshot; not a writer or file reader."""
    receipts: dict
    binding: str | None
    pending: Intent | None = None
    private: bool = False
    durable: bool = False
    exclusive: bool = False
    initial_empty_confirmed: bool = False


@dataclass(frozen=True)
class CurrentTarget:
    captured_at: datetime
    revision: str | None
    targets: dict
    pages: tuple[FakePage | NormalizedPage, ...]
    complete_archive_all: bool = False
    identities_verified: bool = False
    source_verified: bool = False
    source_complete: bool = False
    owner_sharing_verified: bool = False
    sharing_state: str = 'UNKNOWN'
    approved_sharing_state: str = 'UNKNOWN'
    public_safe_attested: bool = False
    sole_writer: bool = False
    # Distinct manual pages require explicit owner attribution. Unknown extra
    # rows are not inferred to be manual and block the entire plan.
    manual_page_ids: frozenset[str] = field(default_factory=frozenset)
    manual_ownership_verified: bool = False
    # Caller verified that a previously indexed identity disappeared,
    # became private/restricted, or otherwise ceased public eligibility.
    source_eligibility_loss_verified: bool = False
    # The official acquisition adapter compares current option ID/name/color
    # metadata with the privately retained approved seed-option digest. ID
    # equality alone cannot detect a same-ID renamed/swapped option.
    option_metadata_unchanged_verified: bool = False
    # Consistency witness for the exact returned observation. Not an
    # authentication signature or substitute for separate owner authority.
    observation_digest: str | None = None


@dataclass(frozen=True)
class RunSuccess:
    """Completed run receipt from future separately reviewed infrastructure.

    A planning attempt, scheduler start or failed run cannot produce one.
    Hash is a consistency witness, not a signature/authentication.
    """
    run_key: str
    completed_at: datetime
    reviewed_plan_digest: str
    applied_changes: int
    receipt_digest: str
    verified: bool = False


@dataclass(frozen=True)
class CadenceState:
    schedule_authorized: bool = False
    utc_time: time = DEFAULT_UTC_TIME
    # Explicit complete private history; no guessing from a last-run timestamp.
    complete_history_verified: bool = False
    successes: tuple[RunSuccess, ...] = ()
    last_success: RunSuccess | None = None
    pending_run: str | None = None


@dataclass(frozen=True)
class ManualRequest:
    request_id: str
    requested_at: datetime
    owner_authorized: bool = False


def utc_datetime(value):
    return isinstance(value, datetime) and value.utcoffset() == timedelta(0)


def target_observation_digest(target):
    """Bind the exact typed normalized inventory + attestations and source revision.

    This recomputation detects stale/cross-observation substitution, including
    nested property mutations after a snapshot is returned. A caller must
    acquire and attest independently; a hash alone cannot establish trust.
    """
    require(type(target) is CurrentTarget and utc_datetime(target.captured_at)
            and type(target.pages) in (tuple,list)
            and len(target.pages) <= sum(MAX_ROWS.values())
            and all(type(p) in (FakePage,NormalizedPage) and is_uuid(p.page_id)
                    for p in target.pages)
            and type(target.manual_page_ids) is frozenset
            and all(is_uuid(x) for x in target.manual_page_ids),
            'invalid observation digest input')
    envelope = {k:v for k,v in vars(target).items()
                if k not in ('observation_digest','captured_at','pages','manual_page_ids')}
    envelope['captured_at'] = target.captured_at.isoformat()
    # Stable page identity order but exact page contents/proof fields. Do not
    # reconstruct or substitute prior expected properties in this digest.
    envelope['pages'] = [{'kind':'NORMALIZED' if type(p) is NormalizedPage else 'FAKE',
                          'page':asdict(p)} for p in sorted(target.pages,key=lambda p:p.page_id)]
    envelope['manual_page_ids'] = sorted(target.manual_page_ids)
    return digest(envelope)


def success_receipt_digest(run_key, completed_at, reviewed_plan_digest, applied_changes):
    """Deterministic receipt shape only. Calling this does not record success."""
    return digest({'run_key': run_key, 'completed_at_utc': completed_at.isoformat(),
                   'reviewed_plan_digest': reviewed_plan_digest,
                   'applied_changes': applied_changes})


def valid_run_key(key):
    if not isinstance(key, str):
        return False
    if key.startswith('manual:'):
        return is_uuid(key.removeprefix('manual:'))
    m = SLOT.fullmatch(key)
    if m is None:
        return False
    try:
        value = datetime.fromisoformat(m[1]).date()
        return value.strftime('%Y-%m-%d') == m[1] and value.day in (1,16)
    except (ValueError, TypeError):
        return False


def validate_schedule(cadence, now):
    require(type(cadence) is CadenceState and utc_datetime(now),
            'invalid UTC run calendar')
    require(type(cadence.schedule_authorized) is bool and cadence.complete_history_verified is True
            and type(cadence.utc_time) is time and cadence.utc_time.utcoffset() == timedelta(0)
            and cadence.pending_run is None, 'unknown or pending run history; review')
    require(type(cadence.successes) is tuple and len(cadence.successes) <= MAX_HISTORY,
            'incomplete or oversized run receipt history')
    keys, receipt_ids = set(), set()
    previous = None
    for s in cadence.successes:
        require(type(s) is RunSuccess and s.verified is True and valid_run_key(s.run_key)
                and utc_datetime(s.completed_at) and s.completed_at <= now
                and is_digest(s.reviewed_plan_digest) and type(s.applied_changes) is int
                and 0 <= s.applied_changes <= sum(MAX_ROWS.values()) * 2
                and is_digest(s.receipt_digest) and s.receipt_digest ==
                success_receipt_digest(s.run_key, s.completed_at, s.reviewed_plan_digest, s.applied_changes),
                'invalid completed run receipt')
        require(s.run_key not in keys and s.receipt_digest not in receipt_ids
                and (previous is None or previous < s.completed_at), 'ambiguous run receipt history')
        # A success after an approved manual request may finish on a later day;
        # a calendar success cannot precede its own scheduled slot.
        if s.run_key.startswith('calendar:'):
            slot_date = datetime.fromisoformat(s.run_key.removeprefix('calendar:')).date()
            slot_at = datetime.combine(slot_date, cadence.utc_time, tzinfo=timezone.utc)
            require(slot_at <= s.completed_at, 'calendar success precedes run slot')
        keys.add(s.run_key)
        receipt_ids.add(s.receipt_digest)
        previous = s.completed_at
    expected_last = cadence.successes[-1] if cadence.successes else None
    require(cadence.last_success == expected_last, 'last-success receipt disagrees with complete history')
    # A successful actual change would require a new ownership/versioned
    # reconciliation ledger. The v1 seed intent cannot be rebound to it.
    require(all(s.applied_changes == 0 for s in cadence.successes),
            'successor ownership ledger required for prior reconciliation changes')
    return keys


def due_slot(cadence, now, manual=None):
    keys = validate_schedule(cadence, now)
    if manual is not None:
        require(type(manual) is ManualRequest and manual.owner_authorized is True
                and is_uuid(manual.request_id) and utc_datetime(manual.requested_at)
                and manual.requested_at <= now, 'manual run lacks verified owner authorization')
        key = f'manual:{manual.request_id}'
        return (key, None) if key not in keys else (key, 'manual run already completed')
    if not cadence.schedule_authorized:
        return None, 'calendar not authorized'
    if now.day not in (1,16) or now.timetz() < cadence.utc_time:
        return None, 'outside UTC calendar slot'
    key = f'calendar:{now.date().isoformat()}'
    # Only the matching calendar receipt or a verified manual completion
    # on that UTC day satisfies the slot; an earlier delayed calendar run
    # never substitutes for it. The complete history can contain a manual
    # completion even when a different receipt is the most recent one.
    if key in keys or any(s.run_key.startswith('manual:') and
                          s.completed_at.date() == now.date() for s in cadence.successes):
        return key, 'slot already satisfied by verified success'
    return key, None


def report(status, reason, *, run_key=None, counts=None, operation=None):
    """Aggregate reasons only; operation is an explicitly private local plan."""
    return {'status': status, 'reason': reason, 'run_key': run_key,
            'counts': counts if counts is not None else {},
            'operation': operation, 'writes': 0, 'success_recorded': False,
            'archive': False, 'delete': False, 'unpublish': False, 'publish': False}


def exact_old_ownership(prior, ownership):
    validate_plan(prior)
    require(type(ownership) is SeedOwnership and ownership.private is True
            and ownership.durable is True and ownership.exclusive is True
            and ownership.initial_empty_confirmed is True
            and ownership.binding == prior['plan_digest'] and ownership.pending is None,
            'exact private completed seed ownership required; pending stops')
    rows = {(r['catalog'],r['key']): r for r in prior['rows']}
    require(type(ownership.receipts) is dict and set(ownership.receipts) == set(rows),
            'seed receipt inventory is incomplete or unknown')
    page_ids = set()
    for key, receipt in ownership.receipts.items():
        require(type(receipt) is Receipt and receipt.intent == row_intent(prior, rows[key])
                and is_uuid(receipt.page_id) and receipt.page_id not in page_ids,
                'ambiguous or mismatched seed ownership receipt')
        page_ids.add(receipt.page_id)
    return rows


def verified_target(current, target, now):
    require(type(target) is CurrentTarget and utc_datetime(target.captured_at)
            and timedelta(0) <= now-target.captured_at <= MAX_AGE,
            'stale or future target/source evidence')
    require(is_digest(target.observation_digest) and
            target.observation_digest == target_observation_digest(target),
            'current normalized observation proof changed or missing')
    require(target.complete_archive_all is True and target.identities_verified is True
            and target.sole_writer is True and target.public_safe_attested is True
            and target.option_metadata_unchanged_verified is True
            and target.owner_sharing_verified is True
            and target.sharing_state in ('DRAFT','PUBLISHED')
            and target.approved_sharing_state == target.sharing_state,
            'target identity, completeness or current owner sharing unverified')
    # public_url None alone does not establish either privacy or sharing.
    require(type(target.source_eligibility_loss_verified) is bool,
            'ambiguous source eligibility evidence')
    if current is None:
        require(target.source_eligibility_loss_verified is True,
                'fresh complete current plan unavailable')
    else:
        validate_plan(current)
        require(target.revision == current['expected_revision']
                and target.targets == current['targets']
                and target.source_verified is True and target.source_complete is True,
                'fresh reviewed current revision/source/target unverified')
    return target


def canonical_row_url(catalog, prop, target):
    name = 'Repository' if catalog == 'Projects' else 'Canonical URL'
    url = prop[target['properties'][name]]['url']
    try:
        host = urlsplit(url).hostname
        require(host is not None, 'invalid canonical URL')
        canonical = canonical_public_url(url, {host})
        if catalog == 'Projects':
            require(host == 'github.com' and canonical.count('/') == 4,
                    'invalid public repository URL identity')
            return canonical.casefold()
        return canonical
    except (TypeError, ValueError, AttributeError):
        raise Blocked('invalid or ambiguous canonical URL') from None


def normalize_properties(catalog, properties, t):
    require(type(properties) is dict and set(properties) == set(t['properties'].values()),
            'unexpected normalized page property IDs')
    for field_name, typ in t['schema'].items():
        validate_property_value(typ, properties[t['properties'][field_name]])
    # Complete normalized plain-text/date/multiselect semantics also validate
    # bounds and prevent representation-only drift from becoming an update.
    normalize_expected(properties)
    return canonical_row_url(catalog, properties, t)


def projected_urls(rows, targets):
    urls = {}
    for key, row in rows.items():
        catalog = key[0]
        url = normalize_properties(catalog, row['properties'], targets[catalog])
        ident = (catalog,url)
        require(ident not in urls, 'duplicate normalized planned URL')
        urls[ident] = key
    return urls


def verify_inventory(prior, old_rows, ownership, current_target):
    require(type(current_target.pages) in (tuple,list)
            and len(current_target.pages) <= sum(MAX_ROWS.values()),
            'target archive-all inventory missing or over bound')
    targets = prior['targets']
    by_parent = {(t['database_id'],t['source_id']): c for c,t in targets.items()}
    receipt_by_id = {r.page_id:k for k,r in ownership.receipts.items()}
    manual = current_target.manual_page_ids
    require(type(manual) is frozenset and all(is_uuid(x) for x in manual)
            and not manual.intersection(receipt_by_id)
            and (not manual or current_target.manual_ownership_verified is True),
            'manual ownership unverified or overlaps seed receipts')
    observed_ids = set()
    observed_urls = {}
    counts = dict.fromkeys(CATALOGS, 0)
    for page in current_target.pages:
        require(type(page) in (FakePage, NormalizedPage) and is_uuid(page.page_id)
                and page.page_id not in observed_ids
                and page.archived is False and page.in_trash is False,
                'duplicate, archived, trashed or malformed target row')
        # FakePage is the synthetic fixture type; a real acquisition
        # observation must be fully verified normalized metadata-only page.
        if type(page) is NormalizedPage:
            require(page.children_empty_verified is True
                    and page.complete_properties_verified is True,
                    'incomplete actual normalized metadata page')
        observed_ids.add(page.page_id)
        catalog = by_parent.get((page.database_id,page.source_id))
        require(catalog is not None, 'wrong target page ancestry')
        counts[catalog] += 1
        require(counts[catalog] <= MAX_ROWS[catalog], 'target catalog exceeds bound')
        if current_target.sharing_state == 'DRAFT':
            require(page.public_url is None, 'unexpected public URL on private draft')
        elif page.public_url is not None:
            # ACL/public boundary still comes from the separate owner
            # attestation, not from this field. Reject malformed URL signals.
            try:
                u = urlsplit(page.public_url)
                require(isinstance(page.public_url,str) and 0<len(page.public_url)<=2000
                        and u.scheme=='https' and bool(u.hostname)
                        and u.netloc==u.hostname and u.path.startswith('/')
                        and not u.username and not u.password and not u.query and not u.fragment
                        and '?' not in page.public_url and '#' not in page.public_url
                        and not any(c.isspace() or ord(c)<32 or ord(c)==127 for c in page.public_url),
                        'invalid published page URL')
            except (ValueError,TypeError,AttributeError):
                raise Blocked('invalid published page URL') from None
        url = normalize_properties(catalog,page.properties,targets[catalog])
        ident = (catalog,url)
        require(ident not in observed_urls, 'ambiguous duplicate existing canonical URL')
        old = receipt_by_id.get(page.page_id)
        if old is not None:
            require(old[0] == catalog and normalize_expected(page.properties) ==
                    normalize_expected(old_rows[old]['properties']),
                    'receipt-owned page changed or moved; owner review required')
            observed_urls[ident] = ('OWNED', old)
        else:
            require(page.page_id in manual, 'unknown extra row; no adoption or cleanup')
            observed_urls[ident] = ('MANUAL', page.page_id)
    require(observed_ids == set(receipt_by_id) | manual,
            'receipt-owned or owner-declared manual row missing')
    # Existing manual rows remain immutable; they count against target limit.
    return observed_urls, counts


def plan_reconciliation(prior_plan, current_plan, *, ownership, target, cadence, now, manual=None):
    """Return a private exact proposal or safe aggregate hold; never execute.

    Caller must supply complete independently normalized page evidence and
    reviewed source manifests. While a v1 ledger is active, any actual changes
    remain a proposal only; do not use its write_intent/write_receipt to apply.
    A future writer must also durably claim run_key, revalidate exact evidence,
    obtain scoped update/create permissions, and persist new lineage/success.
    """
    run_key = None
    try:
        prior = deepcopy(prior_plan)
        current = deepcopy(current_plan)
        ownership = deepcopy(ownership)
        target = deepcopy(target)
        old_rows = exact_old_ownership(prior, ownership)
        run_key, not_due = due_slot(cadence, now, manual)
        if not_due:
            return report('NOT_DUE', not_due, run_key=run_key)
        t = verified_target(current, target, now)
        require(t.targets == prior['targets'], 'target identity or schema changed since seed')
        if t.source_eligibility_loss_verified:
            return report('SUSPEND_REVIEW', 'previous public source eligibility lost; owner review only',
                          run_key=run_key)
        new_rows = {(r['catalog'],r['key']):r for r in current['rows']}
        if not set(old_rows).issubset(new_rows):
            return report('SUSPEND_REVIEW','previously indexed identity missing; owner review only',
                          run_key=run_key, counts={'missing':len(set(old_rows)-set(new_rows))})
        projected_urls(old_rows, prior['targets'])
        new_urls = projected_urls(new_rows, prior['targets'])
        existing, counts = verify_inventory(prior,old_rows,ownership,t)
        for ident, key in new_urls.items():
            if ident in existing:
                kind, owner = existing[ident]
                # A different owned row is also a conflict (including URL
                # swaps) until an explicit identity-migration policy exists.
                require(kind == 'OWNED' and owner == key,
                        'planned URL collides with manual or other owned row')
        creates=[];updates=[];unchanged=0
        for key,row in sorted(new_rows.items()):
            if key in old_rows:
                old=old_rows[key]
                if normalize_expected(row['properties']) == normalize_expected(old['properties']):
                    unchanged+=1
                    continue
                updates.append({'catalog':key[0],'key':key[1],
                                'page_id':ownership.receipts[key].page_id,
                                'before_digest':old['digest'],
                                'before_semantic_digest':digest(normalize_expected(old['properties'])),
                                'properties':row['properties'],'digest':row['digest']})
            else:
                counts[key[0]]+=1
                require(counts[key[0]]<=MAX_ROWS[key[0]], 'manual plus owned rows would exceed catalog bound')
                creates.append(deepcopy(row))
        summary={'updates':len(updates),'creates':len(creates),'unchanged':unchanged,
                 'manual_preserved':len(t.manual_page_ids)}
        if not creates and not updates:
            return report('NOOP','no metadata changes; no success recorded by planner',
                          run_key=run_key,counts=summary)
        # Private deterministic plan, not authority to apply. The immutable
        # old seed receipt digest anchors only the old reviewed content.
        operation={'run_key':run_key,'seed_plan_digest':prior['plan_digest'],
                   'current_plan_digest':current['plan_digest'],
                   'expected_revision':current['expected_revision'],
                   'sharing_state':t.sharing_state,
                   'captured_at_utc':t.captured_at.isoformat(),
                   'target_observation_digest':t.observation_digest,
                   'target_identity_digest':digest(t.targets),
                   'target_inventory_digest':digest(sorted(
                       [(p.page_id,p.database_id,p.source_id,normalize_expected(p.properties),p.public_url,
                         p.archived,p.in_trash,'NORMALIZED' if type(p) is NormalizedPage else 'FAKE')
                        for p in t.pages],key=lambda x:x[0])),
                   'manual_page_ids_digest':digest(sorted(t.manual_page_ids)),
                   'updates':updates,'creates':creates,
                   'requires_successor_ledger':True,'requires_separate_write_authorization':True}
        operation['operation_digest']=digest(operation)
        return report('PLAN','private proposal only; no writes or run success',run_key=run_key,
                      counts=summary,operation=operation)
    except (Blocked, TypeError, ValueError, AttributeError, KeyError, OverflowError):
        # Category only, not raw metadata, IDs or provider error payloads.
        return report('HOLD','unsafe, incomplete or ambiguous reconciliation evidence; owner review',
                      run_key=run_key)
