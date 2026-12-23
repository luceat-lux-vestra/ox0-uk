"""In-memory mock-only first-seed rehearsal; absolutely no Notion/API writer.

The plan and its source revision are already reviewed inputs. The fake
adapter represents independently verified source/target snapshots. This
does not implement real authentication, durable disk storage, sharing
verification, Notion response normalization or retry/recovery automation.
"""
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import re
from urllib.parse import urlsplit
from uuid import UUID
from hub_projection import Blocked, digest, require

CATALOGS = ('Projects', 'Publications')
SCHEMAS = {
    'Projects': {'Name': 'title', 'Repository': 'url',
                 'Language': 'rich_text', 'Kind': 'select'},
    'Publications': {'Title': 'title', 'Source': 'select', 'Kind': 'select',
                     'Published': 'date', 'Revised': 'date',
                     'Language': 'rich_text', 'Canonical URL': 'url',
                     'Topics': 'multi_select'},
}
MAX_ROWS = {'Projects': 25, 'Publications': 1000}
HEX_REV = re.compile(r'[0-9a-f]{64}')


def is_uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def is_digest(v):
    return isinstance(v, str) and HEX_REV.fullmatch(v) is not None


def nonempty_token(v):
    return (isinstance(v, str) and bool(v) and v == v.strip() and
            len(v) <= 512 and all(ord(c) >= 32 and ord(c) != 127 for c in v))


def compute_plan_digest(plan):
    """Deterministic ordered rows, typed logical target schema and source revision."""
    return digest({k: plan[k] for k in ('expected_revision', 'targets', 'rows')})


def planned_url(target, properties, name):
    value = properties[target['properties'][name]]['url']
    try:
        parts = urlsplit(value)
    except (ValueError, TypeError, AttributeError):
        raise Blocked('invalid planned public URL') from None
    require(isinstance(value, str) and parts.scheme == 'https' and bool(parts.hostname)
            and parts.netloc == parts.hostname and not parts.query and not parts.fragment
            and parts.path.startswith('/') and parts.path != '/', 'invalid planned public URL')
    return value


def validate_property_value(typ, value):
    require(type(value) is dict and set(value) == {typ},
            'unexpected planned property type')
    v = value[typ]
    if typ in ('title', 'rich_text'):
        require(type(v) is list and len(v) <= 100 and (typ != 'title' or bool(v)),
                'invalid planned text payload')
        for fragment in v:
            require(type(fragment) is dict and set(fragment) == {'text'}
                    and type(fragment['text']) is dict and set(fragment['text']) == {'content'}
                    and isinstance(fragment['text']['content'], str)
                    and 0 < len(fragment['text']['content']) <= 2000,
                    'invalid planned text fragment')
        if typ == 'title':
            require(any(x['text']['content'].strip() for x in v), 'empty planned title')
    elif typ == 'select':
        require(type(v) is dict and set(v) == {'id'} and nonempty_token(v['id']),
                'invalid planned select option')
    elif typ == 'multi_select':
        require(type(v) is list and len(v) <= 100 and all(
            type(x) is dict and set(x) == {'id'} and nonempty_token(x['id']) for x in v),
            'invalid planned multi-select options')
        require(len({x['id'] for x in v}) == len(v), 'duplicate planned option IDs')
    elif typ == 'date':
        if v is not None:
            require(type(v) is dict and set(v) == {'start'} and isinstance(v['start'], str),
                    'invalid planned date payload')
            try:
                d = datetime.fromisoformat(v['start'].replace('Z', '+00:00'))
                require(d.utcoffset() == timedelta(0), 'planned date is not UTC')
            except (ValueError, TypeError, AttributeError):
                raise Blocked('invalid planned UTC date') from None
    elif typ == 'url':
        require(isinstance(v, str), 'invalid planned URL payload')
    else:
        raise Blocked('unknown planned property type')


def validate_plan(plan):
    require(type(plan) is dict and set(plan) == {'expected_revision', 'targets', 'rows', 'plan_digest'},
            'invalid plan envelope')
    require(is_digest(plan['expected_revision']) and is_digest(plan['plan_digest']),
            'invalid approved revision or digest')
    targets = plan['targets']
    require(type(targets) is dict and set(targets) == set(CATALOGS), 'exact two targets required')
    for catalog in CATALOGS:
        target = targets[catalog]
        require(type(target) is dict and set(target) ==
                {'landing_id', 'database_id', 'source_id', 'schema', 'properties'},
                'invalid target metadata')
        require(all(is_uuid(target[k]) for k in ('landing_id', 'database_id', 'source_id')),
                'invalid target identities')
        require(target['schema'] == SCHEMAS[catalog], 'unexpected target schema')
        properties = target['properties']
        require(type(properties) is dict and set(properties) == set(target['schema'])
                and all(nonempty_token(v) for v in properties.values())
                and len(set(properties.values())) == len(properties), 'ambiguous property IDs')
    project, pubs = (targets[x] for x in CATALOGS)
    require(project['landing_id'] == pubs['landing_id'], 'distinct landing identities')
    require(len({project['landing_id'], project['database_id'], project['source_id'],
                 pubs['database_id'], pubs['source_id']}) == 5,
            'target database/source/landing identity collision')
    rows = plan['rows']
    require(type(rows) in (list, tuple) and len(rows) <= sum(MAX_ROWS.values()),
            'row inventory exceeds bounds')
    seen = set()
    urls = {catalog: set() for catalog in CATALOGS}
    counts = dict.fromkeys(CATALOGS, 0)
    for row in rows:
        require(type(row) is dict and set(row) == {'catalog', 'key', 'properties', 'digest'},
                'unexpected planned row envelope')
        catalog = row['catalog']
        require(isinstance(catalog, str) and catalog in CATALOGS and nonempty_token(row['key']),
                'invalid planned row identity')
        ident = (catalog, row['key'])
        require(ident not in seen and is_digest(row['digest']), 'duplicate or invalid planned row')
        seen.add(ident)
        props = row['properties']
        t = targets[catalog]
        require(type(props) is dict, 'planned properties not an object')
        require(set(props) == set(t['properties'].values()),
                'unexpected, named or missing planned property IDs')
        # Exact create-only property IDs and typed payloads; no private ledger key.
        for name, typ in t['schema'].items():
            validate_property_value(typ, props[t['properties'][name]])
        require(digest(props) == row['digest'], 'planned row digest mismatch')
        url = planned_url(t, props, 'Repository' if catalog == 'Projects' else 'Canonical URL')
        # No implicit adoption or identity matching by URL, even if duplicate keys differ.
        canonical = url.rstrip('/')
        require(canonical not in urls[catalog], 'duplicate planned canonical URL')
        urls[catalog].add(canonical)
        counts[catalog] += 1
        require(counts[catalog] <= MAX_ROWS[catalog], 'catalog exceeds bound')
    require(compute_plan_digest(plan) == plan['plan_digest'], 'reviewed plan digest mismatch')
    return counts


@dataclass(frozen=True)
class Intent:
    catalog: str
    key: str
    revision: str
    plan_digest: str
    field_digest: str


@dataclass(frozen=True)
class Receipt:
    intent: Intent
    page_id: str


@dataclass
class FakeLedger:
    """Durability is simulated by reusing this object across executions.

    Atomic intent and receipt writes are modeling assumptions. A real private
    storage implementation needs separate qualification (fsync, excluding
    concurrent writers, crash semantics and ACLs).
    """
    private: bool = True
    durable: bool = True
    exclusive: bool = True
    binding: str | None = None
    initial_empty_confirmed: bool = False
    pending: Intent | None = None
    receipts: dict = field(default_factory=dict)
    fail_pending_save: bool = False
    fail_receipt_save: bool = False
    pending_writes: int = 0
    receipt_writes: int = 0

    def write_intent(self, intent):
        require(self.pending is None and not self.fail_pending_save,
                'cannot persist a unique private intent')
        require(self.binding in (None, intent.plan_digest), 'ledger binding changed')
        self.binding = intent.plan_digest
        self.initial_empty_confirmed = True
        self.pending = intent
        self.pending_writes += 1

    def write_receipt(self, receipt):
        ident = (receipt.intent.catalog, receipt.intent.key)
        require(self.pending == receipt.intent and ident not in self.receipts
                and all(receipt.page_id != r.page_id for r in self.receipts.values())
                and not self.fail_receipt_save, 'cannot persist verified receipt')
        # One atomic update in this purely in-memory fake; no real storage.
        self.receipts[ident] = receipt
        self.pending = None
        self.receipt_writes += 1


@dataclass(frozen=True)
class FakePage:
    page_id: str
    database_id: str
    source_id: str
    properties: dict
    public_url: str | None = None
    archived: bool = False
    in_trash: bool = False


class SimulatedInterruption(Blocked):
    pass


@dataclass(frozen=True)
class Fault:
    stage: str
    action: str
    ordinal: int = 1


class FakeSeedAdapter:
    """Only an in-memory synthetic service model; no generic client hook.

    Faults are predeclared events, not arbitrary callbacks or live requests.
    Both database and data source ancestry are modeled as independent fields.
    """
    def __init__(self, plan, pages=(), fault=None):
        self.revision = plan['expected_revision']
        self.targets = deepcopy(plan['targets'])
        self.head_verified = True
        self.source_verified = True
        self.identities_verified = True
        self.complete_archive_all = True
        self.private = True
        self.draft = True
        self.unused_history_verified = True
        self.sole_writer = True
        self.landing_public_url = None
        self.pages = deepcopy(list(pages))
        common = {'interrupt', 'revision_drift', 'head_drift', 'source_drift',
                  'privacy_drift', 'writer_drift', 'inventory_drift', 'foreign_page'}
        allowed = {k: common for k in ('initial_preflight', 'before_intent', 'after_intent',
                                      'create_before_insert', 'before_receipt',
                                      'after_receipt', 'final_readback')}
        allowed['create_after_insert'] = common | {'lost_response', 'malformed_ack', 'wrong_ack_id'}
        allowed['read_page'] = common | {'wrong_parent', 'wrong_properties', 'public_page',
                                       'missing_page', 'duplicate_page', 'archived_page'}
        require(fault is None or (type(fault) is Fault and fault.stage in allowed
                and fault.action in allowed[fault.stage] and type(fault.ordinal) is int
                and fault.ordinal > 0), 'unsupported synthetic fault')
        self.fault = fault
        self.fault_used = False
        self.create_calls = 0
        self.snapshot_calls = 0
        self.page_reads = 0
        self._next_id = 100000

    def allocate_page_id(self):
        while True:
            self._next_id += 1
            candidate = str(UUID(int=self._next_id))
            if candidate not in {p.page_id for p in self.pages}:
                return candidate

    def event(self, stage, ordinal):
        fault = self.fault
        if fault is None or self.fault_used or (fault.stage, fault.ordinal) != (stage, ordinal):
            return None
        self.fault_used = True
        action = fault.action
        if action == 'interrupt':
            raise SimulatedInterruption('synthetic interruption; no automatic retry')
        if action == 'revision_drift':
            self.revision = 'f' * 64 if self.revision != 'f' * 64 else 'e' * 64
        elif action == 'head_drift':
            self.head_verified = False
        elif action == 'source_drift':
            self.source_verified = False
        elif action == 'privacy_drift':
            self.private = False
        elif action == 'writer_drift':
            self.sole_writer = False
        elif action == 'inventory_drift':
            self.complete_archive_all = False
        elif action == 'foreign_page':
            t = self.targets['Projects']
            self.pages.append(FakePage(self.allocate_page_id(), t['database_id'], t['source_id'], {}))
        elif action == 'lost_response':
            raise SimulatedInterruption('synthetic create acknowledgment lost; no automatic retry')
        elif action in {'malformed_ack', 'wrong_ack_id', 'wrong_parent', 'wrong_properties',
                        'public_page', 'missing_page', 'duplicate_page', 'archived_page'}:
            return action
        else:
            raise Blocked('unknown synthetic fault action')
        return None

    def snapshot(self):
        self.snapshot_calls += 1
        return deepcopy(self.pages)

    def create_page(self, catalog, properties, ordinal, *, revision, target, expected_ids):
        # Deliberate fake model: only synthetic row data; never private ledger key.
        self.create_calls += 1
        self.event('create_before_insert', ordinal)
        # Model an operation-boundary check in addition to caller preflights.
        # A real API cannot generally offer combined source/target atomicity.
        require(self.head_verified is True and self.source_verified is True
                and self.revision == revision and self.targets[catalog] == target
                and self.identities_verified is True and self.complete_archive_all is True
                and self.private is True and self.draft is True and self.sole_writer is True
                and self.landing_public_url is None
                and len(self.pages) == len(expected_ids)
                and {p.page_id for p in self.pages} == expected_ids,
                'synthetic operation-boundary drift')
        t = self.targets[catalog]
        page = FakePage(self.allocate_page_id(), t['database_id'], t['source_id'], deepcopy(properties))
        self.pages.append(page)
        event = self.event('create_after_insert', ordinal)
        if event == 'malformed_ack':
            return {'unexpected': True}
        if event == 'wrong_ack_id':
            return {'id': self.allocate_page_id()}
        return {'id': page.page_id}

    def read_page(self, page_id, ordinal):
        self.page_reads += 1
        found = [p for p in self.pages if p.page_id == page_id]
        require(len(found) == 1, 'synthetic page read missing or ambiguous')
        copy = deepcopy(found[0])
        event = self.event('read_page', ordinal)
        if event == 'missing_page':
            return None
        if event:
            data = dict(vars(copy))
            if event == 'wrong_parent':
                data['source_id'] = str(UUID(int=12345))
            elif event == 'wrong_properties':
                data['properties'] = {}
            elif event == 'public_page':
                data['public_url'] = 'https://example.test/public'
            elif event == 'archived_page':
                data['archived'] = True
            elif event == 'duplicate_page':
                self.pages.append(deepcopy(copy))
            return FakePage(**data)
        return copy


def row_intent(plan, row):
    return Intent(row['catalog'], row['key'], plan['expected_revision'],
                  plan['plan_digest'], row['digest'])


def exact_page(page, target, properties, page_id):
    require(type(page) is FakePage and is_uuid(page_id) and page.page_id == page_id
            and page.database_id == target['database_id'] and page.source_id == target['source_id']
            and page.public_url is None and page.archived is False and page.in_trash is False
            and page.properties == properties and digest(page.properties) == digest(properties),
            'synthetic exact page readback mismatch')


def check_snapshot(plan, adapter, ledger, planned, *, pending=None, prospective=None):
    require(adapter.head_verified is True and adapter.source_verified is True
            and adapter.revision == plan['expected_revision'], 'source/head revision changed')
    require(adapter.identities_verified is True and adapter.complete_archive_all is True
            and adapter.targets == plan['targets'], 'target identity/schema/inventory changed')
    require(adapter.private is True and adapter.draft is True and adapter.sole_writer is True
            and adapter.landing_public_url is None, 'target is not private exclusive draft')
    require(ledger.private is True and ledger.durable is True and ledger.exclusive is True,
            'private durable exclusive ledger required')
    require(ledger.pending == pending, 'unknown pending intent; owner reconciliation required')
    require(type(ledger.receipts) is dict, 'invalid receipt inventory')
    receipts = dict(ledger.receipts)
    if receipts or pending is not None:
        require(ledger.binding == plan['plan_digest'] and ledger.initial_empty_confirmed is True,
                'receipt origin/revision not established')
    else:
        require(ledger.binding is None and ledger.initial_empty_confirmed is False
                and adapter.unused_history_verified is True, 'empty unused draft not verified')
    if prospective is not None:
        r = prospective
        ident = (r.intent.catalog, r.intent.key)
        require(pending is not None and r.intent == pending and ident not in receipts,
                'prospective receipt not bound to pending intent')
        receipts[ident] = r
    expected_ids = set()
    for ident, r in receipts.items():
        require(ident in planned and type(r) is Receipt and r.intent == row_intent(plan, planned[ident])
                and is_uuid(r.page_id) and r.page_id not in expected_ids,
                'unknown, malformed or duplicate receipt')
        expected_ids.add(r.page_id)
    pages = adapter.snapshot()
    require(type(pages) is list and all(type(p) is FakePage and is_uuid(p.page_id) for p in pages),
            'malformed archive-all inventory')
    require(len(pages) == len(expected_ids) and {p.page_id for p in pages} == expected_ids,
            'unknown/missing/duplicate row; no adoption or cleanup')
    by_id = {p.page_id: p for p in pages}
    for ident, receipt in receipts.items():
        row = planned[ident]
        exact_page(by_id[receipt.page_id], plan['targets'][row['catalog']],
                   row['properties'], receipt.page_id)


def simulate(plan, adapter, ledger, *, execute=False):
    """Read-only default. Explicit execution is synthetic only.

    A pending intent from an earlier interrupted run stops even a new explicit
    execution. Known exact receipts may resume only with the unchanged plan and
    independently reverified private complete inventory. No unknown-row adoption,
    retry, compensation, update, delete/archive or publication operation exists.
    """
    require(type(adapter) is FakeSeedAdapter and type(ledger) is FakeLedger and type(execute) is bool,
            'exact fake adapter/ledger required; no real client accepted')
    return _simulate_checked(plan, adapter, ledger, execute=execute)


def _simulate_checked(plan, adapter, ledger, *, execute=False):
    # Shared only between the exact in-memory and local SQLite ledger test
    # paths. Keep the adapter concrete and synthetic even at this internal
    # entry point; no arbitrary API client/transport/callback is accepted.
    require(type(execute) is bool,'explicit synthetic execution flag required')
    if type(adapter) is not FakeSeedAdapter:
        from official_fixture_adapter import OfficialFixtureAdapter
        from durable_ledger import DurableLedger
        require(type(adapter) is OfficialFixtureAdapter and type(ledger) is DurableLedger,
                'exact synthetic adapter and durable ledger required; no real client accepted')
    if type(ledger) is not FakeLedger:
        from durable_ledger import DurableLedger
        require(type(ledger) is DurableLedger,
                'exact local durable ledger required')
    try:
        plan = deepcopy(plan)
        counts = validate_plan(plan)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
        if isinstance(exc, Blocked):
            raise
        raise Blocked('invalid reviewed plan') from None
    planned = {(r['catalog'], r['key']): r for r in plan['rows']}
    if execute:
        adapter.event('initial_preflight', 1)
    check_snapshot(plan, adapter, ledger, planned)
    confirmed_before = len(ledger.receipts)
    if not execute:
        return {'mode': 'PLAN', 'planned': sum(counts.values()), 'confirmed': confirmed_before,
                'remaining': sum(counts.values()) - confirmed_before, 'create_calls': 0,
                'published': False}
    start_calls = adapter.create_calls
    for ordinal, (ident, row) in enumerate(planned.items(), 1):
        if ident in ledger.receipts:
            continue
        adapter.event('before_intent', ordinal)
        check_snapshot(plan, adapter, ledger, planned)
        intent = row_intent(plan, row)
        ledger.write_intent(intent)
        adapter.event('after_intent', ordinal)
        check_snapshot(plan, adapter, ledger, planned, pending=intent)
        # There is deliberately no retry or exception recovery around creation.
        ack = adapter.create_page(row['catalog'], deepcopy(row['properties']), ordinal,
                                  revision=plan['expected_revision'],
                                  target=plan['targets'][row['catalog']],
                                  expected_ids={r.page_id for r in ledger.receipts.values()})
        require(type(ack) is dict and set(ack) == {'id'} and is_uuid(ack['id'])
                and all(ack['id'] != r.page_id for r in ledger.receipts.values()),
                'malformed or duplicate create acknowledgment; reconcile privately')
        returned = adapter.read_page(ack['id'], ordinal)
        exact_page(returned, plan['targets'][row['catalog']], row['properties'], ack['id'])
        receipt = Receipt(intent, ack['id'])
        adapter.event('before_receipt', ordinal)
        # Independently recheck full aggregate membership, source revision,
        # target-sharing/schema and exact proposed page before saving receipt.
        check_snapshot(plan, adapter, ledger, planned, pending=intent, prospective=receipt)
        ledger.write_receipt(receipt)
        adapter.event('after_receipt', ordinal)
    adapter.event('final_readback', max(1, len(planned)))
    check_snapshot(plan, adapter, ledger, planned)
    require(set(ledger.receipts) == set(planned), 'complete readback not established')
    return {'mode': 'FAKE_EXECUTE', 'planned': sum(counts.values()),
            'confirmed': len(ledger.receipts), 'remaining': 0,
            'create_calls': adapter.create_calls - start_calls, 'published': False}
