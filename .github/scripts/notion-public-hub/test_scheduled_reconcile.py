import unittest
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone

from fake_seed_protocol import FakePage, Receipt, row_intent, digest
from notion_response import NormalizedPage
from scheduled_reconcile import (
    SeedOwnership, CurrentTarget, CadenceState, ManualRequest, RunSuccess,
    plan_reconciliation, success_receipt_digest, target_observation_digest, validate_schedule,
)
from test_fake_seed_protocol import make_plan, row, sign, uid, text

NOW = datetime(2027,1,1,0,10,tzinfo=timezone.utc)
DUE_TIME = time(0,5,tzinfo=timezone.utc)


def seal_target(target):
    # Synthetic test acquisition witness. Actual fixture adapter computes
    # this only after normalized evidence and source/target proof binding.
    return replace(target,observation_digest=target_observation_digest(target))


def success(key, finished_at, reviewed_plan_digest, changes=0):
    return RunSuccess(key,finished_at,reviewed_plan_digest,changes,
                      success_receipt_digest(key,finished_at,reviewed_plan_digest,changes),True)


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.prior = make_plan()
        self.current = deepcopy(self.prior)
        self.current['expected_revision'] = 'b'*64
        sign(self.current)
        receipts={}; pages=[]
        for index, r in enumerate(self.prior['rows'],101):
            key=(r['catalog'],r['key'])
            receipt=Receipt(row_intent(self.prior,r),uid(index))
            receipts[key]=receipt
            t=self.prior['targets'][r['catalog']]
            pages.append(FakePage(receipt.page_id,t['database_id'],t['source_id'],
                                  deepcopy(r['properties'])))
        self.ownership=SeedOwnership(receipts,self.prior['plan_digest'],None,True,True,True,True)
        self.target=seal_target(CurrentTarget(NOW,self.current['expected_revision'],deepcopy(self.current['targets']),
                                  tuple(pages),True,True,True,True,True,'DRAFT','DRAFT',True,True,
                                  option_metadata_unchanged_verified=True))
        self.cadence=CadenceState(True,DUE_TIME,True)

    def plan(self, current=None, *, target=None, ownership=None, cadence=None, now=NOW, manual=None,
             seal=True):
        candidate=self.target if target is None else target
        if seal:
            candidate=seal_target(candidate)
        return plan_reconciliation(self.prior, self.current if current is None else current,
                                   ownership=self.ownership if ownership is None else ownership,
                                   target=candidate,
                                   cadence=self.cadence if cadence is None else cadence,
                                   now=now,manual=manual)

    def assert_status(self,result,status):
        self.assertEqual(result['status'],status,result)
        self.assertEqual(result['writes'],0)
        for key in ('publish','unpublish','archive','delete','success_recorded'):
            self.assertIs(result[key],False)
        if status!='PLAN':
            self.assertIsNone(result['operation'])

    def one_change(self):
        p=deepcopy(self.current)
        pid=p['targets']['Projects']['properties']['Language']
        p['rows'][0]['properties'][pid]={'rich_text':text('Kotlin')}
        return sign(p,row_index=0)

    def manual_page(self,index=99):
        t=self.prior['targets']['Projects']
        r=row(t,'Projects',index)
        return FakePage(uid(999),t['database_id'],t['source_id'],r['properties'])

    def with_successes(self,*receipts):
        return replace(self.cadence,successes=tuple(receipts),
                       last_success=receipts[-1] if receipts else None)

    def test_no_change_is_pure_noop(self):
        before=deepcopy((self.prior,self.current,self.ownership,self.target,self.cadence))
        result=self.plan()
        self.assert_status(result,'NOOP')
        self.assertEqual(result['counts'],{'updates':0,'creates':0,'unchanged':3,'manual_preserved':0})
        self.assertEqual((self.prior,self.current,self.ownership,self.target,self.cadence),before)
        self.assertEqual(result['run_key'],'calendar:2027-01-01')

    def test_exact_owned_update_and_new_create_private_plan_only(self):
        p=self.one_change()
        new=row(p['targets']['Projects'],'Projects',3)
        p['rows'].append(new);sign(p)
        before=deepcopy((p,self.target,self.ownership))
        result=self.plan(p)
        self.assert_status(result,'PLAN')
        op=result['operation']
        self.assertEqual(result['counts'],{'updates':1,'creates':1,'unchanged':2,'manual_preserved':0})
        update=op['updates'][0]
        ident=(self.prior['rows'][0]['catalog'],self.prior['rows'][0]['key'])
        self.assertEqual(update['page_id'],self.ownership.receipts[ident].page_id)
        self.assertEqual(update['before_digest'],self.ownership.receipts[ident].intent.field_digest)
        self.assertEqual(update['digest'],p['rows'][0]['digest'])
        self.assertEqual(op['creates'],[new])
        self.assertTrue(op['requires_successor_ledger'] and op['requires_separate_write_authorization'])
        self.assertEqual(op['operation_digest'],digest({k:v for k,v in op.items() if k!='operation_digest'}))
        self.assertEqual((p,self.target,self.ownership),before)
        self.assertEqual(self.ownership.binding,self.prior['plan_digest'])

    def test_missing_or_private_source_suspends_not_removes(self):
        p=deepcopy(self.current)
        p['rows'].pop(0);sign(p)
        self.assert_status(self.plan(p),'SUSPEND_REVIEW')
        t=replace(self.target,source_eligibility_loss_verified=True,
                  revision=None,source_verified=False,source_complete=False)
        result=plan_reconciliation(self.prior,None,ownership=self.ownership,target=seal_target(t),
                                   cadence=self.cadence,now=NOW)
        self.assert_status(result,'SUSPEND_REVIEW')

    def test_current_plan_target_identity_or_revision_changes_hold(self):
        p=deepcopy(self.current)
        p['targets']['Projects']['source_id']=uid(900);sign(p)
        self.assert_status(self.plan(p,target=replace(self.target,targets=p['targets'])),'HOLD')
        self.assert_status(self.plan(target=replace(self.target,revision='c'*64)),'HOLD')

    def test_incomplete_prior_pending_or_unknown_receipt_holds(self):
        r=dict(self.ownership.receipts);r.pop(next(iter(r)))
        for ownership in (replace(self.ownership,receipts=r),
                          replace(self.ownership,pending=self.prior['rows'][0]),
                          replace(self.ownership,binding='z'*64),
                          replace(self.ownership,private=False),
                          replace(self.ownership,durable=False),
                          replace(self.ownership,exclusive=False)):
            with self.subTest(ownership=ownership):
                self.assert_status(self.plan(ownership=ownership),'HOLD')
        r=dict(self.ownership.receipts);k1,k2=list(r)[:2]
        r[k2]=replace(r[k2],page_id=r[k1].page_id)
        self.assert_status(self.plan(ownership=replace(self.ownership,receipts=r)),'HOLD')

    def test_incomplete_stale_owner_visibility_and_source_hold(self):
        for flag in ('complete_archive_all','identities_verified','source_verified',
                     'source_complete','owner_sharing_verified','public_safe_attested','sole_writer',
                     'option_metadata_unchanged_verified'):
            self.assert_status(self.plan(target=replace(self.target,**{flag:False})),'HOLD')
        self.assert_status(self.plan(target=replace(self.target,captured_at=NOW-timedelta(minutes=6))),'HOLD')
        self.assert_status(self.plan(target=replace(self.target,captured_at=NOW+timedelta(seconds=1))),'HOLD')
        self.assert_status(self.plan(target=replace(self.target,sharing_state='PUBLISHED')),'HOLD')

    def test_observation_binding_rejects_missing_and_stale_nested_page_or_attestation(self):
        # A changed observation must be acquired and sealed afresh; retaining
        # the old proof cannot convert a draft into a published target.
        old=self.target
        stale=replace(old,sharing_state='PUBLISHED',approved_sharing_state='PUBLISHED')
        self.assert_status(self.plan(self.one_change(),target=stale,seal=False),'HOLD')
        self.assert_status(self.plan(self.one_change(),target=replace(old,observation_digest=None),seal=False),'HOLD')
        changed=deepcopy(old)
        p=changed.pages[0]
        ident=self.prior['targets']['Projects']['properties']['Language']
        p.properties[ident]={'rich_text':text('manual edit')}
        self.assert_status(self.plan(self.one_change(),target=changed,seal=False),'HOLD')
        # Same ID and semantic values, but a changed proof flag is still a
        # different observation and cannot use a stale normalized digest.
        p=old.pages[0]
        normalized=NormalizedPage(p.page_id,p.database_id,p.source_id,p.properties,
                                  p.public_url,p.archived,p.in_trash,True,True)
        bound=seal_target(replace(old,pages=(normalized,)+old.pages[1:]))
        unverified=replace(bound,pages=(replace(normalized,complete_properties_verified=False),)+bound.pages[1:])
        self.assert_status(self.plan(target=unverified,seal=False),'HOLD')
        self.assert_status(self.plan(target=bound,seal=False),'NOOP')

    def test_option_metadata_continuity_attestation_is_required_and_default_denied(self):
        self.assert_status(self.plan(self.one_change(),target=replace(
            self.target,option_metadata_unchanged_verified=False)),'HOLD')
        args={k:v for k,v in vars(self.target).items() if k!='option_metadata_unchanged_verified'}
        default_target=CurrentTarget(**args)
        self.assertIs(default_target.option_metadata_unchanged_verified,False)
        self.assert_status(self.plan(self.one_change(),target=default_target),'HOLD')

    def test_published_requires_explicit_owner_sharing_and_supports_inherited_url(self):
        t=replace(self.target,sharing_state='PUBLISHED',approved_sharing_state='PUBLISHED')
        self.assert_status(self.plan(target=t),'NOOP')   # null page URL does not prove privacy
        pages=(replace(t.pages[0],public_url='https://public.example.test/page'),)+t.pages[1:]
        self.assert_status(self.plan(target=replace(t,pages=pages)),'NOOP')
        self.assert_status(self.plan(target=replace(t,pages=pages,owner_sharing_verified=False)),'HOLD')
        self.assert_status(self.plan(target=replace(self.target,pages=pages)),'HOLD')

    def test_manual_distinct_page_preserved_with_explicit_attribution(self):
        page=self.manual_page()
        t=replace(self.target,pages=self.target.pages+(page,),
                  manual_page_ids=frozenset({page.page_id}),manual_ownership_verified=True)
        p=self.one_change()
        result=self.plan(p,target=t)
        self.assert_status(result,'PLAN')
        self.assertEqual(result['counts']['manual_preserved'],1)
        self.assertNotIn(page.page_id,[r['page_id'] for r in result['operation']['updates']])
        self.assertEqual(result['operation']['creates'],[])
        self.assert_status(self.plan(p,target=replace(t,manual_ownership_verified=False)),'HOLD')

    def test_unknown_manual_or_missing_declared_page_holds(self):
        page=self.manual_page()
        t=replace(self.target,pages=self.target.pages+(page,))
        self.assert_status(self.plan(target=t),'HOLD')
        t=replace(self.target,manual_page_ids=frozenset({page.page_id}),manual_ownership_verified=True)
        self.assert_status(self.plan(target=t),'HOLD')
        t=replace(self.target,pages=self.target.pages[1:])
        self.assert_status(self.plan(target=t),'HOLD')

    def test_manual_existing_url_collision_never_adopts(self):
        page=self.manual_page()
        t=replace(self.target,pages=self.target.pages+(page,),
                  manual_page_ids=frozenset({page.page_id}),manual_ownership_verified=True)
        p=deepcopy(self.current)
        p['rows'].append(row(p['targets']['Projects'],'Projects',99));sign(p)
        self.assert_status(self.plan(p,target=t),'HOLD')

    def test_duplicate_normalized_repo_url_case_alias_holds(self):
        page=self.manual_page()
        props=deepcopy(page.properties)
        prop_id=self.current['targets']['Projects']['properties']['Repository']
        props[prop_id]={'url':'https://github.com/EXAMPLE-OWNER/REPO-0'}
        page=replace(page,properties=props)
        t=replace(self.target,pages=self.target.pages+(page,),
                  manual_page_ids=frozenset({page.page_id}),manual_ownership_verified=True)
        self.assert_status(self.plan(target=t),'HOLD')
        p=deepcopy(self.current);new=row(p['targets']['Projects'],'Projects',99)
        new['properties'][prop_id]={'url':'https://github.com/EXAMPLE-OWNER/REPO-0'}
        new['digest']=digest(new['properties']);p['rows'].append(new);sign(p)
        self.assert_status(self.plan(p),'HOLD')

    def test_duplicate_id_moved_and_archived_rows_hold(self):
        p=self.target.pages[0]
        for pages in (self.target.pages+(p,),
                      (replace(p,source_id=uid(555)),)+self.target.pages[1:],
                      (replace(p,archived=True),)+self.target.pages[1:],
                      (replace(p,in_trash=True),)+self.target.pages[1:]):
            self.assert_status(self.plan(target=replace(self.target,pages=pages)),'HOLD')

    def test_manual_edit_even_if_matching_new_desired_value_holds(self):
        p=self.one_change()
        actual=replace(self.target.pages[0],properties=p['rows'][0]['properties'])
        self.assert_status(self.plan(p,target=replace(self.target,pages=(actual,)+self.target.pages[1:])),
                           'HOLD')

    def test_owned_url_swap_is_ambiguous_hold(self):
        p=deepcopy(self.current);prop=p['targets']['Projects']['properties']['Repository']
        r1,r2=p['rows'][:2]
        r1['properties'][prop],r2['properties'][prop]=r2['properties'][prop],r1['properties'][prop]
        r1['digest']=digest(r1['properties']);r2['digest']=digest(r2['properties']);sign(p)
        self.assert_status(self.plan(p),'HOLD')

    def test_semantic_normalization_prevents_false_drift_or_update(self):
        old=self.target.pages[-1]
        props=deepcopy(old.properties)
        schema=self.prior['targets']['Publications']['properties']
        props[schema['Topics']]['multi_select'].reverse()
        props[schema['Published']]={'date':{'start':'2026-12-23T12:00:00+00:00'}}
        props[schema['Title']]={'title':text('Art')+text('icle 0')}
        page=NormalizedPage(old.page_id,old.database_id,old.source_id,props,None,False,False,True,True)
        t=replace(self.target,pages=self.target.pages[:-1]+(page,))
        p=deepcopy(self.current);p['rows'][-1]['properties']=deepcopy(props);sign(p,row_index=2)
        self.assert_status(self.plan(p,target=t),'NOOP')
        self.assert_status(self.plan(p,target=replace(t,pages=t.pages[:-1]+(replace(page,children_empty_verified=False),))),
                           'HOLD')
        self.assert_status(self.plan(p,target=replace(t,pages=t.pages[:-1]+(replace(page,complete_properties_verified=False),))),
                           'HOLD')
        props[schema['Title']]={'title':text('changed')}
        altered=replace(page,properties=props)
        self.assert_status(self.plan(target=replace(t,pages=t.pages[:-1]+(altered,))),'HOLD')

    def test_calendar_first_sixteenth_utc_and_due_time_only(self):
        for now in (NOW.replace(day=2), NOW.replace(hour=0,minute=4)):
            self.assert_status(self.plan(now=now,target=replace(self.target,captured_at=now)),'NOT_DUE')
        now=NOW.replace(day=16)
        self.assert_status(self.plan(now=now,target=replace(self.target,captured_at=now)),'NOOP')
        self.assert_status(self.plan(cadence=replace(self.cadence,schedule_authorized=False)),'NOT_DUE')
        self.assert_status(self.plan(now=NOW.astimezone(timezone(timedelta(hours=9)))),'HOLD')

    def test_manual_requires_authorized_stable_request(self):
        now=NOW.replace(day=3);t=replace(self.target,captured_at=now)
        mr=ManualRequest(uid(501),now,True)
        self.assert_status(self.plan(self.one_change(),target=t,now=now,manual=mr),'PLAN')
        self.assert_status(self.plan(target=t,now=now,manual=replace(mr,owner_authorized=False)),'HOLD')
        self.assert_status(self.plan(target=t,now=now,manual=replace(mr,request_id='unknown')),'HOLD')
        self.assert_status(self.plan(target=t,now=now,manual=replace(mr,requested_at=now+timedelta(seconds=1))),'HOLD')

    def test_verified_last_success_or_manual_same_utc_day_satisfies_calendar(self):
        for key in ('calendar:2027-01-01','manual:'+uid(501)):
            s=success(key,NOW-timedelta(minutes=1),self.prior['plan_digest'])
            self.assert_status(self.plan(cadence=self.with_successes(s)),'NOT_DUE')
        old=success('calendar:2026-12-16',NOW-timedelta(days=16),self.prior['plan_digest'])
        self.assert_status(self.plan(cadence=self.with_successes(old)),'NOOP')

    def test_calendar_receipt_requires_exact_scheduled_time(self):
        slot_at=datetime.combine(NOW.date(),DUE_TIME)
        for finished_at,expected in ((slot_at-timedelta(microseconds=1),"HOLD"),
                                     (slot_at,"NOT_DUE"),
                                     (slot_at+timedelta(microseconds=1),"NOT_DUE")):
            with self.subTest(finished_at=finished_at):
                receipt=success("calendar:2027-01-01",finished_at,self.prior["plan_digest"])
                result=self.plan(cadence=self.with_successes(receipt))
                self.assert_status(result,expected)
                if expected=="HOLD":
                    with self.assertRaisesRegex(ValueError,"calendar success precedes run slot"):
                        validate_schedule(self.with_successes(receipt),NOW)
        # An approved manual success is not a calendar receipt and can
        # satisfy the same UTC day even before the configured slot.
        manual=success("manual:"+uid(501),slot_at-timedelta(minutes=1),self.prior["plan_digest"])
        self.assert_status(self.plan(cadence=self.with_successes(manual)),"NOT_DUE")

    def test_only_matching_calendar_or_manual_day_satisfies_slot(self):
        plan_digest=self.prior["plan_digest"]
        slot_at=datetime.combine(NOW.date(), DUE_TIME)
        delayed=success("calendar:2026-12-16",slot_at-timedelta(minutes=1),plan_digest)
        self.assert_status(self.plan(cadence=self.with_successes(delayed)),"NOOP")
        previous_manual=success("manual:"+uid(501),slot_at-timedelta(days=1),plan_digest)
        self.assert_status(self.plan(cadence=self.with_successes(previous_manual,delayed)),"NOOP")
        same_day_manual=success("manual:"+uid(502),slot_at-timedelta(minutes=2),plan_digest)
        self.assert_status(self.plan(cadence=self.with_successes(same_day_manual,delayed)),"NOT_DUE")
        matching=success("calendar:2027-01-01",slot_at,plan_digest)
        self.assert_status(self.plan(cadence=self.with_successes(delayed,matching)),"NOT_DUE")
        with self.subTest("manual receipt not verified"):
            self.assert_status(self.plan(cadence=self.with_successes(replace(same_day_manual,verified=False),delayed)),"HOLD")

    def test_completed_manual_identity_cannot_replay_after_later_success(self):
        first=success('manual:'+uid(501),NOW-timedelta(hours=2),self.prior['plan_digest'])
        later=success('manual:'+uid(502),NOW-timedelta(hours=1),self.prior['plan_digest'])
        mr=ManualRequest(uid(501),NOW-timedelta(hours=3),True)
        self.assert_status(self.plan(cadence=self.with_successes(first,later),manual=mr),'NOT_DUE')

    def test_incomplete_pending_invalid_or_successor_history_blocks(self):
        s=success('calendar:2027-01-01',NOW-timedelta(minutes=1),self.prior['plan_digest'])
        states=(replace(self.cadence,complete_history_verified=False),
                replace(self.cadence,pending_run='calendar:2027-01-01'),
                replace(self.cadence,last_success=s),
                self.with_successes(replace(s,verified=False)),
                self.with_successes(replace(s,receipt_digest='f'*64)),
                self.with_successes(s,s),
                self.with_successes(success(s.run_key,s.completed_at,s.reviewed_plan_digest,changes=1)))
        for state in states:
            with self.subTest(state=state):
                self.assert_status(self.plan(cadence=state),'HOLD')


if __name__ == '__main__':
    unittest.main()
