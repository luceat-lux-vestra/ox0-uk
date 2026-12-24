import unittest
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid5,NAMESPACE_URL
import hub_projection as hp
from durable_ledger import DurableLedger
from official_fixture_adapter import FixtureTransport,simulate_official_seed,rich_fragment
from current_fixture_projection import (approved_options_digest,read_current_fixture,
    CurrentProjectionRead,assemble_current,current_target_from)
from scheduled_reconcile import SeedOwnership,CadenceState,ManualRequest,plan_reconciliation
import test_official_fixture_adapter as fixture
import test_source_assembly as source_fixtures
from test_hub_projection import source_fixture,NOW,uid

class CurrentNormalizedIntegration(unittest.TestCase):
    def test_seed_receipts_to_published_normalized_inventory_noop_plan_hold(self):
        plan,b,auth=fixture.official_fixture()
        option_anchor=approved_options_digest(plan,b)
        transport=FixtureTransport(plan,b)
        with TemporaryDirectory() as private:
            path=Path(private)/"ledger.db"
            with DurableLedger.create(path) as ledger:
                seeded=simulate_official_seed(plan,transport,ledger,auth,now=NOW,execute=True)
                self.assertEqual(seeded["confirmed"],57)
            # Fixture-only observed published state, no publish action exists.
            b_public=replace(deepcopy(b),private_sharing_attested=False,new_draft_attested=False)
            b_public.landing["public_url"]="https://public.example.test/hub"
            transport=FixtureTransport(plan,b_public,pages=transport.pages)
            for row in transport.pages:row["public_url"]="https://public.example.test/page-"+row["id"]
            sources=source_fixtures.assembled_sources()
            registry={(s.source,r["canonical_url"]):str(uuid5(NAMESPACE_URL,r["canonical_url"]))
                      for s in sources for r in s.records if r["native_id"] is None}

            def snapshot(t=transport):
                return read_current_fixture(plan,t,NOW,expected_option_digest=option_anchor,
                      sharing_state="PUBLISHED",approved_sharing_state="PUBLISHED",
                      owner_sharing_verified=True,approved_root_block_ids=b.approved_root_block_ids)
            def proposal(source,inv1,inv2):
                return assemble_current(CurrentProjectionRead(uid(701),source_fixture(),source,inv1),
                    CurrentProjectionRead(uid(702),source_fixture(),source,inv2),registry,NOW)
            with DurableLedger.open(path) as ledger:
                before=sha256(path.read_bytes()).hexdigest()
                owner=SeedOwnership(ledger.receipts,ledger.binding,ledger.pending,ledger.private,
                                    ledger.durable,ledger.exclusive,ledger.initial_empty_confirmed)
                inv1=snapshot();inv2=snapshot()
                p=proposal(sources,inv1,inv2)
                cadence=CadenceState(complete_history_verified=True)
                manual=ManualRequest(uid(733),NOW,True)
                t=current_target_from(p,inv2)
                result=plan_reconciliation(plan,p.plan,ownership=owner,target=t,cadence=cadence,now=NOW,manual=manual)
                self.assertEqual(result["status"],"NOOP",result)
                self.assertEqual(transport.create_calls,0)
                # New public metadata + new public identity: actual current
                # two-snapshot source projection and normalized inventory
                # produce one exact proposal, not an update execution.
                blog=sources[0]
                changed=dict(blog.records[0],title="새 공개 제목")
                new=dict(changed,title="New public item fixture",
                         canonical_url="https://blog.ox0.uk/fixture-new",native_id="f"*24)
                rev=replace(blog,records=(changed,*blog.records[1:],new),
                            urls=(*blog.urls,new["canonical_url"]),evidence_digest=hp.digest("new public evidence"))
                now_sources=(rev,*sources[1:])
                inv_actual=snapshot()
                mutated_page=replace(inv_actual.pages[0],properties={})
                forged=replace(inv_actual,pages=(mutated_page,*inv_actual.pages[1:]))
                with self.assertRaises(hp.Blocked):
                    proposal(now_sources,forged,snapshot())
                p2=proposal(now_sources,snapshot(),snapshot())
                with self.assertRaises(hp.Blocked):
                    current_target_from(p2,forged)
                result=plan_reconciliation(plan,p2.plan,ownership=owner,target=current_target_from(p2,snapshot()),
                                           cadence=cadence,now=NOW,manual=manual)
                self.assertEqual(result["status"],"PLAN",result)
                drift_target=current_target_from(p2,snapshot())
                drift_target.pages[0].properties.clear()
                rejected=plan_reconciliation(plan,p2.plan,ownership=owner,target=drift_target,
                                             cadence=cadence,now=NOW,manual=manual)
                self.assertEqual(rejected["status"],"HOLD")
                self.assertEqual(result["counts"]["updates"],1)
                self.assertEqual(result["counts"]["creates"],1)
                self.assertTrue(result["operation"]["requires_successor_ledger"])
                self.assertEqual(transport.create_calls,0)
                self.assertEqual(sha256(path.read_bytes()).hexdigest(),before)
                # Option ID has stayed the same but visible color/name can
                # drift; normalizer/scope must refuse old approved metadata.
                transport.catalogs["Projects"].source["properties"]["Kind"]["select"]["options"][0]["color"]="green"
                with self.assertRaises(hp.Blocked):snapshot()
                self.assertEqual(transport.create_calls,0)
                self.assertEqual(sha256(path.read_bytes()).hexdigest(),before)

    def test_reviewed_release_hosts_retained_across_current_snapshots(self):
        plan,b,auth=fixture.official_fixture(release=True)
        t=FixtureTransport(plan,b)
        hosts=fixture.RELEASE_HOSTS
        opt=approved_options_digest(plan,b)
        with TemporaryDirectory() as private:
            with DurableLedger.create(Path(private)/"ledger.db") as ledger:
                simulate_official_seed(plan,t,ledger,auth,now=NOW,execute=True)
        def snapshot(**kwargs):
            return read_current_fixture(plan,t,NOW,expected_option_digest=opt,
                  sharing_state="DRAFT",approved_sharing_state="DRAFT",owner_sharing_verified=True,
                  approved_root_block_ids=b.approved_root_block_ids,**kwargs)
        with self.assertRaises(hp.Blocked):snapshot(extra_hosts=hosts)
        with self.assertRaises(hp.Blocked):snapshot()
        with self.assertRaises(hp.Blocked):snapshot(extra_hosts={"Books":("other.example.test",)},
                    expected_extra_hosts_digest=hp.digest(hosts))
        inv=snapshot(extra_hosts=hosts,expected_extra_hosts_digest=hp.digest(hosts))
        self.assertEqual(len(inv.pages),59)
        src=fixture.release_sources()
        reg={(s.source,r["canonical_url"]):str(uuid5(NAMESPACE_URL,r["canonical_url"]))
             for s in src for r in s.records if r["native_id"] is None}
        a=CurrentProjectionRead(uid(123),source_fixture(),src,inv)
        b=replace(deepcopy(a),acquisition_id=uid(124))
        with self.assertRaises(hp.Blocked):assemble_current(a,b,reg,NOW)
        p=assemble_current(a,b,reg,NOW,extra_hosts=hosts)
        self.assertEqual(len(current_target_from(p,inv).pages),59)
        with self.assertRaises(hp.Blocked):
            current_target_from(p,replace(inv,extra_hosts=()))

    def test_current_projection_uses_same_registry_alias_policy(self):
        plan,b,_=fixture.official_fixture()
        inv=read_current_fixture(plan,FixtureTransport(plan,b),NOW,expected_option_digest=approved_options_digest(plan,b),
                    sharing_state="DRAFT",approved_sharing_state="DRAFT",owner_sharing_verified=True,
                    approved_root_block_ids=b.approved_root_block_ids)
        sources=source_fixtures.assembled_sources()
        ek=next(p for p in sources if p.source=="EK")
        original=ek.records[0]["canonical_url"]
        iri="https://ek.ox0.uk/concepts/한글"
        uri=hp.canonical_public_url(iri,hp.KNOWN_HOSTS["EK"])
        reg={(p.source,r["canonical_url"]):str(uuid5(NAMESPACE_URL,r["canonical_url"]))
             for p in sources for r in p.records if r["native_id"] is None}
        stable=reg.pop(("EK",original))
        changed=replace(ek,urls=tuple(uri if x==original else x for x in ek.urls),
                        records=(dict(ek.records[0],canonical_url=uri),*ek.records[1:]),
                        evidence_digest=hp.digest("Unicode fixture"))
        sources=tuple(changed if p.source=="EK" else p for p in sources)
        a=CurrentProjectionRead(uid(981),source_fixture(),sources,inv)
        b=replace(deepcopy(a),acquisition_id=uid(982))
        literal=assemble_current(a,b,{**reg,("EK",iri):stable},NOW)
        self.assertEqual(literal,assemble_current(a,b,{**reg,("EK",uri):stable},NOW))
        self.assertIn("EK:registry:"+stable,{r["key"] for r in literal.plan["rows"]})
        with self.assertRaisesRegex(hp.Blocked,"duplicate canonical registry URL"):
            assemble_current(a,b,{**reg,("EK",iri):stable,("EK",uri):stable},NOW)

    def test_inventory_acquisition_witness_before_freshness(self):
        plan,b,_=fixture.official_fixture()
        option_anchor=approved_options_digest(plan,b)
        sources=source_fixtures.assembled_sources()
        registry={(s.source,r["canonical_url"]):str(uuid5(NAMESPACE_URL,r["canonical_url"]))
                  for s in sources for r in s.records if r["native_id"] is None}
        def snapshot(captured_at):
            boundary=replace(b,captured_at=captured_at)
            return read_current_fixture(plan,FixtureTransport(plan,boundary),captured_at,
                        expected_option_digest=option_anchor,sharing_state="DRAFT",
                        approved_sharing_state="DRAFT",owner_sharing_verified=True,
                        approved_root_block_ids=b.approved_root_block_ids)

        fresh1=snapshot(NOW-hp.timedelta(minutes=1))
        fresh2=snapshot(NOW)
        self.assertEqual(fresh1.metadata_digest,fresh2.metadata_digest)
        self.assertNotEqual(fresh1.acquisition_digest,fresh2.acquisition_digest)
        a=CurrentProjectionRead(uid(81),source_fixture(),sources,fresh1)
        z=CurrentProjectionRead(uid(82),source_fixture(),sources,fresh2)
        proposal=assemble_current(a,z,registry,NOW)
        self.assertEqual(proposal.inventory_captured_at,NOW)
        self.assertEqual(proposal.captured_at,fresh1.captured_at)
        self.assertEqual(current_target_from(proposal,fresh2).captured_at,fresh1.captured_at)

        stale=snapshot(NOW-hp.timedelta(minutes=6))
        with self.assertRaises(hp.Blocked):
            assemble_current(replace(a,inventory=stale),z,registry,NOW)
        with self.assertRaisesRegex(hp.Blocked,"unverified or changed current normalized inventory"):
            assemble_current(replace(a,inventory=replace(stale,captured_at=NOW)),z,registry,NOW)
        with self.assertRaises(hp.Blocked):
            current_target_from(proposal,replace(fresh2,acquisition_digest=stale.acquisition_digest))

    def test_current_landing_archive_state_required(self):
        plan,b,auth=fixture.official_fixture()
        option_anchor=approved_options_digest(plan,b)
        for field in ("is_archived","in_trash"):
            for value in (True,None,0,"missing"):
                t=FixtureTransport(plan,deepcopy(b))
                if value=="missing":t.boundary.landing.pop(field)
                else:t.boundary.landing[field]=value
                with self.subTest(field=field,value=value),self.assertRaisesRegex(hp.Blocked,"landing identity/archive"):
                    read_current_fixture(plan,t,NOW,expected_option_digest=option_anchor,
                        sharing_state="DRAFT",approved_sharing_state="DRAFT",owner_sharing_verified=True,
                        approved_root_block_ids=b.approved_root_block_ids)
                self.assertEqual(t.read_calls,1)
                self.assertEqual(t.create_calls,0)
    def test_current_inventory_drift_and_proof_binding(self):
        plan,b,auth=fixture.official_fixture()
        option_anchor=approved_options_digest(plan,b)
        t=FixtureTransport(plan,b)
        inv=read_current_fixture(plan,t,NOW,expected_option_digest=option_anchor,
                     sharing_state="DRAFT",approved_sharing_state="DRAFT",owner_sharing_verified=True,
                     approved_root_block_ids=b.approved_root_block_ids)
        with self.assertRaises(hp.Blocked):
            read_current_fixture(plan,t,NOW,expected_option_digest=option_anchor,sharing_state="PUBLISHED",
                      approved_sharing_state="DRAFT",owner_sharing_verified=True,
                      approved_root_block_ids=b.approved_root_block_ids)
        t.boundary.landing["public_url"]="javascript:alert(1)"
        with self.assertRaises(hp.Blocked):
            read_current_fixture(plan,t,NOW,expected_option_digest=option_anchor,sharing_state="PUBLISHED",
                      approved_sharing_state="PUBLISHED",owner_sharing_verified=True,
                      approved_root_block_ids=b.approved_root_block_ids)
        # Distinct acquisition receipt and exact inventory proof required.
        sources=source_fixtures.assembled_sources()
        registry={(s.source,r["canonical_url"]):str(uuid5(NAMESPACE_URL,r["canonical_url"]))
                  for s in sources for r in s.records if r["native_id"] is None}
        one=CurrentProjectionRead(uid(1),source_fixture(),sources,inv)
        with self.assertRaises(hp.Blocked):assemble_current(one,one,registry,NOW)
        second=replace(deepcopy(one),acquisition_id=uid(2))
        p=assemble_current(one,second,registry,NOW)
        for altered in (replace(inv,metadata_digest=hp.digest("different inventory")),
                        replace(inv,captured_at=NOW-hp.timedelta(hours=1)),
                        replace(inv,sharing_state="PUBLISHED",approved_sharing_state="PUBLISHED")):
            with self.assertRaises(hp.Blocked):
                current_target_from(p,altered)
if __name__=="__main__":unittest.main()
