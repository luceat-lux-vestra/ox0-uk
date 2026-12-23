import unittest
from copy import deepcopy
from dataclasses import replace
from uuid import UUID
from fake_seed_protocol import (
    Blocked, CATALOGS, SCHEMAS, FakePage, FakeSeedAdapter, FakeLedger,
    Fault, Receipt, SimulatedInterruption, compute_plan_digest, digest, simulate,
)


def uid(i):
    return str(UUID(int=i))


def text(v):
    return [{'text': {'content': v}}] if v else []


def target(catalog, idx):
    return dict(landing_id=uid(1), database_id=uid(2 + 2*idx),
                source_id=uid(3 + 2*idx), schema=deepcopy(SCHEMAS[catalog]),
                properties={name: f'{idx}-{i}' for i, name in enumerate(SCHEMAS[catalog])})


def row(t, catalog, i):
    if catalog == 'Projects':
        values = {'Name': {'title': text(f'Demo {i}')},
                  'Repository': {'url': f'https://github.com/example-owner/repo-{i}'},
                  'Language': {'rich_text': text('Python')},
                  'Kind': {'select': {'id': 'original'}}}
    else:
        values = {'Title': {'title': text(f'Article {i}')},
                  'Source': {'select': {'id': 'blog'}},
                  'Kind': {'select': {'id': 'article'}},
                  'Published': {'date': {'start': '2026-12-23T12:00:00Z'}},
                  'Revised': {'date': None}, 'Language': {'rich_text': text('en')},
                  'Canonical URL': {'url': f'https://blog.example.test/article-{i}'},
                  'Topics': {'multi_select': [{'id': 'engineering'}, {'id': 'batch'}]}}
    props = {t['properties'][k]: v for k, v in values.items()}
    return {'catalog': catalog, 'key': f'private:{catalog}:{i}', 'properties': props,
            'digest': digest(props)}


def make_plan(n=2, m=1):
    targets = {c: target(c, i) for i, c in enumerate(CATALOGS)}
    plan = {'expected_revision': 'a' * 64, 'targets': targets,
            'rows': [row(targets[c], c, i) for c, count in zip(CATALOGS, (n, m))
                     for i in range(count)]}
    plan['plan_digest'] = compute_plan_digest(plan)
    return plan


def sign(plan, *, row_index=None):
    if row_index is not None:
        r = plan['rows'][row_index]
        r['digest'] = digest(r['properties'])
    plan['plan_digest'] = compute_plan_digest(plan)
    return plan


class FixtureBase(unittest.TestCase):
    def setUp(self):
        self.plan = make_plan()
        self.fake = FakeSeedAdapter(self.plan)
        self.ledger = FakeLedger()

    def assertBlockedNoWrites(self, plan=None, fake=None, ledger=None):
        fake = self.fake if fake is None else fake
        ledger = self.ledger if ledger is None else ledger
        before = (fake.create_calls, ledger.pending_writes, ledger.receipt_writes)
        with self.assertRaises(Blocked):
            simulate(self.plan if plan is None else plan, fake, ledger, execute=True)
        self.assertEqual((fake.create_calls, ledger.pending_writes, ledger.receipt_writes), before)

class SeedTests(FixtureBase):
    def test_default_plan_is_read_only_aggregate(self):
        result = simulate(self.plan, self.fake, self.ledger)
        self.assertEqual(result, {'mode': 'PLAN', 'planned': 3, 'confirmed': 0, 'remaining': 3,
                                  'create_calls': 0, 'published': False})
        self.assertEqual(self.fake.create_calls, 0)
        self.assertEqual(self.ledger.pending_writes, 0)
        self.assertNotIn('private:', str(result))
        self.assertEqual(self.fake.pages, [])

    def test_complete_13_project_44_publication_fixture(self):
        plan = make_plan(13, 44)
        fake, ledger = FakeSeedAdapter(plan), FakeLedger()
        result = simulate(plan, fake, ledger, execute=True)
        self.assertEqual((result['confirmed'], result['create_calls']), (57, 57))
        self.assertFalse(result['published'])
        self.assertEqual(len(fake.pages), 57)
        self.assertEqual(len({p.page_id for p in fake.pages}), 57)
        self.assertEqual(fake.page_reads, 57)
        self.assertEqual((ledger.pending_writes, ledger.receipt_writes), (57, 57))
        self.assertIsNone(ledger.pending)
        self.assertTrue(all(p.public_url is None and not p.archived and not p.in_trash
                            for p in fake.pages))
        self.assertNotIn('private:', repr(fake.pages))

    def test_assembled_unicode_property_digest_compatible(self):
        # The integrated hub_projection uses ensure_ascii=False (Korean and
        # other publication metadata must keep exactly the same digest).
        from hub_projection import digest as integrated_digest
        p = deepcopy(self.plan)
        idx = 2
        pid = p['targets']['Publications']['properties']['Title']
        p['rows'][idx]['properties'][pid] = {'title': text('한글 문서 — 테스트')}
        p['rows'][idx]['digest'] = integrated_digest(p['rows'][idx]['properties'])
        p['plan_digest'] = integrated_digest({k:v for k,v in p.items() if k != 'plan_digest'})
        self.assertEqual(compute_plan_digest(p), p['plan_digest'])
        self.assertEqual(simulate(p, FakeSeedAdapter(p), FakeLedger(), execute=True)['confirmed'], 3)

    def test_exact_rerun_is_noop(self):
        simulate(self.plan, self.fake, self.ledger, execute=True)
        result = simulate(self.plan, self.fake, self.ledger, execute=True)
        self.assertEqual(result['create_calls'], 0)
        self.assertEqual(self.fake.create_calls, 3)
        self.assertEqual(self.ledger.receipt_writes, 3)

    def test_nonempty_unknown_or_archived_initial_inventory_blocks(self):
        t = self.plan['targets']['Projects']
        p = FakePage(uid(99), t['database_id'], t['source_id'], self.plan['rows'][0]['properties'])
        for page in (p, replace(p, archived=True), replace(p, in_trash=True)):
            fake = FakeSeedAdapter(self.plan, pages=(page,))
            with self.subTest(page=page):
                self.assertBlockedNoWrites(fake=fake)

    def test_preflight_privacy_head_share_inventory_and_exclusive_flags(self):
        for flag in ('head_verified', 'source_verified', 'identities_verified',
                     'complete_archive_all', 'private', 'draft', 'unused_history_verified',
                     'sole_writer'):
            fake = FakeSeedAdapter(self.plan)
            setattr(fake, flag, False)
            with self.subTest(flag=flag):
                self.assertBlockedNoWrites(fake=fake)
        self.fake.landing_public_url = 'https://public.example.test'
        self.assertBlockedNoWrites()

    def test_preflight_ledger_authority_and_origin(self):
        for flag in ('private', 'durable', 'exclusive'):
            ledger = FakeLedger()
            setattr(ledger, flag, False)
            with self.subTest(flag=flag):
                self.assertBlockedNoWrites(ledger=ledger)
        self.assertBlockedNoWrites(ledger=FakeLedger(binding='b'*64, initial_empty_confirmed=True))

    def test_changed_revision_or_target_schema_blocks(self):
        self.fake.revision = 'b' * 64
        self.assertBlockedNoWrites()
        self.fake.revision = self.plan['expected_revision']
        self.fake.targets['Projects']['properties']['Name'] = 'wrong-id'
        self.assertBlockedNoWrites()

    def test_plan_digest_and_row_digest_must_match(self):
        p = deepcopy(self.plan)
        p['plan_digest'] = 'b'*64
        self.assertBlockedNoWrites(plan=p)
        p = deepcopy(self.plan)
        p['rows'][0]['digest'] = 'b'*64
        sign(p)
        self.assertBlockedNoWrites(plan=p)

    def test_target_collision_or_malformed_uuid_or_distinct_landing_blocks(self):
        for attr, value in (('database_id', self.plan['targets']['Projects']['database_id']),
                            ('source_id', self.plan['targets']['Projects']['source_id']),
                            ('landing_id', uid(9)), ('source_id', 'not-uuid')):
            p = deepcopy(self.plan)
            p['targets']['Publications'][attr] = value
            sign(p)
            with self.subTest(attr=attr, value=value):
                self.assertBlockedNoWrites(plan=p, fake=FakeSeedAdapter(p))

    def test_duplicate_property_id_and_extra_property_blocks(self):
        p = deepcopy(self.plan)
        x = p['targets']['Projects']['properties']
        x['Name'] = x['Kind']
        sign(p)
        self.assertBlockedNoWrites(plan=p, fake=FakeSeedAdapter(p))
        p = deepcopy(self.plan)
        r = p['rows'][0]
        r['properties']['private_key'] = {'rich_text': text('private')}
        sign(p, row_index=0)
        self.assertBlockedNoWrites(plan=p)

    def test_logical_name_not_property_id_and_wrong_property_payload_blocks(self):
        p = deepcopy(self.plan)
        ids = p['targets']['Projects']['properties']
        r = p['rows'][0]
        r['properties']['Name'] = r['properties'].pop(ids['Name'])
        sign(p, row_index=0)
        self.assertBlockedNoWrites(plan=p)
        for value in ({'title': [{'text': {'content': 'x', 'link': 'https://example.test'}}]},
                      {'title': []}, {'rich_text': text('wrong type')}):
            p = deepcopy(self.plan)
            p['rows'][0]['properties'][ids['Name']] = value
            sign(p, row_index=0)
            with self.subTest(value=value):
                self.assertBlockedNoWrites(plan=p)

    def test_duplicate_key_or_url_blocks(self):
        p = deepcopy(self.plan)
        p['rows'][1]['key'] = p['rows'][0]['key']
        self.assertBlockedNoWrites(plan=sign(p))
        p = deepcopy(self.plan)
        pid = p['targets']['Projects']['properties']['Repository']
        p['rows'][1]['properties'][pid] = p['rows'][0]['properties'][pid]
        self.assertBlockedNoWrites(plan=sign(p, row_index=1))

    def test_nonempty_and_empty_publication_fixture(self):
        p = make_plan(1, 0)
        fake, ledger = FakeSeedAdapter(p), FakeLedger()
        self.assertEqual(simulate(p, fake, ledger, execute=True)['confirmed'], 1)

    def test_bound_projects_count_blocks_before_create(self):
        p = make_plan(26, 0)
        self.assertBlockedNoWrites(plan=p, fake=FakeSeedAdapter(p))


class FaultTests(FixtureBase):
    def test_failed_intent_save_no_create(self):
        self.ledger.fail_pending_save = True
        self.assertBlockedNoWrites()
        self.assertIsNone(self.ledger.pending)
        self.assertEqual(len(self.fake.pages), 0)

    def assertInterrupted(self, stage, action, *, creates, pages, confirmed=0, ordinal=1):
        fake = FakeSeedAdapter(self.plan, fault=Fault(stage, action, ordinal))
        ledger = FakeLedger()
        with self.assertRaises(Blocked):
            simulate(self.plan, fake, ledger, execute=True)
        self.assertTrue(fake.fault_used)
        self.assertEqual(fake.create_calls, creates)
        self.assertEqual(len(fake.pages), pages)
        self.assertEqual(len(ledger.receipts), confirmed)
        self.assertIsNotNone(ledger.pending)
        # Explicit and default attempts cannot adopt an unknown result or
        # retry a possible non-idempotent insertion, even if no page exists.
        for execute in (False, True):
            with self.assertRaises(Blocked):
                simulate(self.plan, fake, ledger, execute=execute)
        self.assertEqual(fake.create_calls, creates)
        return fake, ledger

    def test_crash_after_intent_without_create_still_blocks_replay(self):
        self.assertInterrupted('after_intent', 'interrupt', creates=0, pages=0)

    def test_lost_create_response_malformed_ack_and_wrong_id(self):
        for action in ('lost_response', 'malformed_ack', 'wrong_ack_id'):
            with self.subTest(action=action):
                self.assertInterrupted('create_after_insert', action, creates=1, pages=1)

    def test_wrong_readback_parent_properties_public_missing_or_archived(self):
        for action in ('wrong_parent', 'wrong_properties', 'public_page',
                       'missing_page', 'archived_page'):
            with self.subTest(action=action):
                self.assertInterrupted('read_page', action, creates=1, pages=1)
        self.assertInterrupted('read_page', 'duplicate_page', creates=1, pages=2)

    def test_drift_after_intent_before_create_is_no_write(self):
        for action in ('revision_drift', 'head_drift', 'source_drift', 'privacy_drift',
                       'writer_drift', 'inventory_drift'):
            with self.subTest(action=action):
                self.assertInterrupted('after_intent', action, creates=0, pages=0)

    def test_operation_boundary_drift_creates_no_page(self):
        self.assertInterrupted('create_before_insert', 'writer_drift', creates=1, pages=0)

    def test_source_or_visibility_drift_before_receipt_leaves_pending(self):
        for action in ('source_drift', 'revision_drift', 'privacy_drift'):
            with self.subTest(action=action):
                self.assertInterrupted('before_receipt', action, creates=1, pages=1)

    def test_receipt_persistence_failure_stops_with_pending_and_realized_fake_page(self):
        self.ledger.fail_receipt_save = True
        with self.assertRaises(Blocked):
            simulate(self.plan, self.fake, self.ledger, execute=True)
        self.assertEqual(self.fake.create_calls, 1)
        self.assertEqual(len(self.fake.pages), 1)
        self.assertIsNotNone(self.ledger.pending)
        self.assertEqual(self.ledger.receipts, {})
        self.ledger.fail_receipt_save = False
        with self.assertRaises(Blocked):
            simulate(self.plan, self.fake, self.ledger, execute=True)
        self.assertEqual(self.fake.create_calls, 1)

    def test_crash_after_verified_receipt_can_explicitly_resume_unchanged(self):
        fake = FakeSeedAdapter(self.plan, fault=Fault('after_receipt', 'interrupt', 1))
        with self.assertRaises(SimulatedInterruption):
            simulate(self.plan, fake, self.ledger, execute=True)
        self.assertEqual(len(self.ledger.receipts), 1)
        self.assertIsNone(self.ledger.pending)
        first_id = fake.pages[0].page_id
        preview = simulate(self.plan, fake, self.ledger)
        self.assertEqual((preview['confirmed'], preview['remaining']), (1, 2))
        self.assertEqual(fake.create_calls, 1)
        result = simulate(self.plan, fake, self.ledger, execute=True)
        self.assertEqual(result['create_calls'], 2)
        self.assertEqual(fake.create_calls, 3)
        self.assertEqual(fake.pages[0].page_id, first_id)

    def test_after_first_receipt_unknown_extra_row_prevents_resume(self):
        fake = FakeSeedAdapter(self.plan, fault=Fault('after_receipt', 'foreign_page', 1))
        with self.assertRaises(Blocked):
            simulate(self.plan, fake, self.ledger, execute=True)
        self.assertEqual(fake.create_calls, 1)
        self.assertIsNone(self.ledger.pending)
        self.assertBlockedNoWrites(fake=fake)

    def test_unknown_receipt_duplicate_id_malformed_or_manual_edit_blocks(self):
        simulate(self.plan, self.fake, self.ledger, execute=True)
        confirmed = deepcopy(self.ledger.receipts)
        k1, k2 = list(confirmed)[:2]
        self.ledger.receipts[k2] = replace(confirmed[k2], page_id=confirmed[k1].page_id)
        self.assertBlockedNoWrites()
        self.ledger.receipts = deepcopy(confirmed)
        self.ledger.receipts[('Projects', 'foreign')] = confirmed[k1]
        self.assertBlockedNoWrites()
        self.ledger.receipts = deepcopy(confirmed)
        self.fake.pages[0] = replace(self.fake.pages[0], properties={})
        self.assertBlockedNoWrites()

    def test_final_full_readback_detects_unknown_row_and_never_publishes(self):
        fake = FakeSeedAdapter(self.plan, fault=Fault('final_readback', 'foreign_page', 3))
        with self.assertRaises(Blocked):
            simulate(self.plan, fake, self.ledger, execute=True)
        self.assertEqual(fake.create_calls, 3)
        self.assertEqual(len(self.ledger.receipts), 3)
        self.assertEqual(len(fake.pages), 4)
        self.assertIsNone(self.ledger.pending)
        self.assertBlockedNoWrites(fake=fake)

    def test_explicit_continuation_requires_identical_plan_binding(self):
        fake = FakeSeedAdapter(self.plan, fault=Fault('after_receipt', 'interrupt', 1))
        with self.assertRaises(SimulatedInterruption):
            simulate(self.plan, fake, self.ledger, execute=True)
        p = deepcopy(self.plan)
        p['rows'][1]['key'] = 'different-stable-key'
        sign(p)
        self.assertBlockedNoWrites(plan=p, fake=fake)


if __name__ == '__main__':
    unittest.main()
