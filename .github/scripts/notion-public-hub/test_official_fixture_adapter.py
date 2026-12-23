from copy import deepcopy
from dataclasses import replace
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase,main
from uuid import uuid5,NAMESPACE_URL
import hub_projection as hp
from durable_ledger import DurableLedger
from fake_seed_protocol import Fault,FakeSeedAdapter,FakeLedger,_simulate_checked
from official_fixture_adapter import FixtureTransport,LocalSeedAuthority,simulate_official_seed,read_normalized_page,_read_all
from test_hub_projection import NOW,uid,source_fixture,boundary_fixture
import test_source_assembly as source_fixtures

def official_fixture():
    b=boundary_fixture()
    # Official response includes declared option color; acquire/review this
    # exact schema before creating a plan. No post-plan schema mutation.
    for t in b.targets:
        for p in t.source["properties"].values():
            if p["type"] in ("select","multi_select"):
                for op in p[p["type"]]["options"]:op["color"]="default"
    sources=source_fixtures.assembled_sources()
    registry={(s.source,r["canonical_url"]):str(uuid5(NAMESPACE_URL,r["canonical_url"]))
              for s in sources for r in s.records if r["native_id"] is None}
    one=hp.HubRead(uid(901),source_fixture(),sources,b)
    two=replace(deepcopy(one),acquisition_id=uid(902))
    plan,report=hp.assemble(one,two,registry,NOW)
    _,_,boundary_revision=hp.target_properties(b,NOW)
    authority=LocalSeedAuthority(plan["plan_digest"],plan["expected_revision"],True,hp.digest(boundary_revision))
    return plan,b,authority

class OfficialIntegration(TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"ledger.db"
        self.plan,self.boundary,self.authority=official_fixture()
    def run_fake(self,transport,ledger,*,execute=False,event_fault=None):
        return simulate_official_seed(self.plan,transport,ledger,self.authority,
                                      now=NOW,execute=execute,event_fault=event_fault)
    def test_default_is_no_writes_and_57_valid_official_shape_seed(self):
        t=FixtureTransport(self.plan,self.boundary)
        with DurableLedger.create(self.path) as ledger:
            report=self.run_fake(t,ledger)
            self.assertEqual(report["planned"],57)
            self.assertEqual(t.create_calls,0);self.assertEqual(ledger.receipts,{})
            self.assertIsNone(ledger.pending)
            final=self.run_fake(t,ledger,execute=True)
            self.assertEqual((final["confirmed"],final["create_calls"],final["live_notion_writes"]),(57,57,0))
            self.assertEqual(len(ledger.receipts),57)
            self.assertTrue(all(x["public_url"] is None for x in t.pages))
            self.assertNotIn("private-unreturned",repr(t.pages))
        t2=FixtureTransport(self.plan,self.boundary,pages=t.pages)
        with DurableLedger.open(self.path) as ledger:
            repeat=self.run_fake(t2,ledger,execute=True)
            self.assertEqual(repeat["create_calls"],0)
            self.assertEqual(repeat["confirmed"],57)
    def test_uncertain_503_commit_stops_and_never_replays(self):
        t=FixtureTransport(self.plan,self.boundary,fault="503_committed")
        with DurableLedger.create(self.path) as ledger:
            with self.assertRaises(hp.Blocked):self.run_fake(t,ledger,execute=True)
            self.assertEqual(t.create_calls,1);self.assertEqual(len(t.pages),1)
            self.assertEqual(ledger.receipts,{})
            self.assertIsNotNone(ledger.pending)
        for current in ([],t.pages):
            with DurableLedger.open(self.path) as ledger:
                t2=FixtureTransport(self.plan,self.boundary,pages=current)
                with self.assertRaises(hp.Blocked):self.run_fake(t2,ledger,execute=True)
                self.assertEqual(t2.create_calls,0);self.assertIsNotNone(ledger.pending)
    def test_actual_shape_readback_wrong_parent_and_foreign_row_stop(self):
        for idx,fault in enumerate(("wrong_readback","unknown_foreign_row","malformed_ack","lost_ack"),start=1):
            path=self.path.with_name(f"fault-{idx}.db")
            t=FixtureTransport(self.plan,self.boundary,fault=fault)
            with DurableLedger.create(path) as ledger:
                with self.assertRaises(hp.Blocked):
                    simulate_official_seed(self.plan,t,ledger,self.authority,now=NOW,execute=True)
                self.assertEqual(t.create_calls,1)
                self.assertIsNotNone(ledger.pending);self.assertEqual(ledger.receipts,{})
    def test_known_receipt_can_resume_unchanged_after_reopen(self):
        t=FixtureTransport(self.plan,self.boundary)
        with DurableLedger.create(self.path) as ledger:
            with self.assertRaises(hp.Blocked):
                self.run_fake(t,ledger,execute=True,event_fault=Fault("after_receipt","interrupt",1))
            self.assertEqual(len(ledger.receipts),1);self.assertIsNone(ledger.pending)
        t2=FixtureTransport(self.plan,self.boundary,pages=t.pages)
        with DurableLedger.open(self.path) as ledger:
            result=self.run_fake(t2,ledger,execute=True)
            self.assertEqual((result["confirmed"],result["create_calls"]),(57,56))
    def test_actual_read_shape_option_change_and_boundary_content_drift_block(self):
        for idx,kind in enumerate(("color","paragraph"),start=1):
            t=FixtureTransport(self.plan,self.boundary)
            if kind=="color":
                t.catalogs["Projects"].source["properties"]["Kind"]["select"]["options"][0]["color"]="green"
            else:t.boundary.children[-1]["paragraph"]["rich_text"][0]["text"]["content"]="drifted paragraph"
            with DurableLedger.create(self.path.with_name(f"drift-{idx}.db")) as ledger:
                with self.assertRaises(hp.Blocked):self.run_fake(t,ledger,execute=True)
                self.assertEqual(t.create_calls,0);self.assertIsNone(ledger.pending)
    def test_foreign_row_refused_before_property_or_child_reads_and_missing_cursor(self):
        t=FixtureTransport(self.plan,self.boundary)
        target=self.plan["targets"]["Projects"]
        raw={"object":"page","id":uid(404),"parent":{"type":"data_source_id",
             "data_source_id":self.plan["targets"]["Publications"]["source_id"],
             "database_id":target["database_id"]}}
        before=t.read_calls
        with self.assertRaises(hp.Blocked):
            read_normalized_page(t,raw,target,t.catalogs["Projects"].source)
        self.assertEqual(t.read_calls,before)
        with self.assertRaises(hp.Blocked):
            _read_all(lambda p:{"object":"list","results":[],"has_more":False})
        with self.assertRaises(hp.Blocked):
            _read_all(lambda p:{"object":"list","results":[],"has_more":False,"next_cursor":None},
                      expected_type="page_or_data_source")

    def test_router_and_authority_refuse_arbitrary_endpoint_and_real_client(self):
        t=FixtureTransport(self.plan,self.boundary)
        for method,url in (("GET","https://api.notion.com/v1/pages"),("GET","/users/me"),
                           ("PATCH","/pages/x"),("POST","/pages")):
            with self.assertRaises(hp.Blocked):t.request(method,url)
        self.assertEqual(t.create_calls,0)
        with DurableLedger.create(self.path) as ledger:
            with self.assertRaises(hp.Blocked):
                simulate_official_seed(self.plan,object(),ledger,self.authority,now=NOW,execute=True)
            with self.assertRaises(hp.Blocked):
                simulate_official_seed(self.plan,t,ledger,replace(self.authority,owner_scope_attested=False),
                                       now=NOW,execute=True)
            self.assertIsNone(ledger.pending)

if __name__=="__main__":main()
