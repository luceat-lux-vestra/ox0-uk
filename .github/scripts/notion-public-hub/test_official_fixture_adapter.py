from copy import deepcopy
from dataclasses import replace
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase,main
from unittest.mock import patch
from uuid import uuid5,NAMESPACE_URL
import hub_projection as hp
from durable_ledger import DurableLedger
from fake_seed_protocol import Fault,FakeSeedAdapter,FakeLedger,_simulate_checked
from official_fixture_adapter import FixtureTransport,LocalSeedAuthority,OfficialFixtureAdapter,simulate_official_seed,read_normalized_page,_read_all
from test_hub_projection import NOW,uid,source_fixture,boundary_fixture
from test_fake_seed_protocol import sign,text
import test_source_assembly as source_fixtures

RELEASE_HOSTS={"Books":("books.example.test",),"Research":("papers.example.test",)}

def release_sources():
    sources=source_fixtures.assembled_sources()
    out=[]
    for src in sources:
        if src.source not in RELEASE_HOSTS:
            out.append(src);continue
        url=f"https://{RELEASE_HOSTS[src.source][0]}/released"
        rec={"source":src.source,"canonical_url":url,"title":"Public release fixture",
             "kind":"Book" if src.source=="Books" else "Paper","language":"en",
             "published":None,"revised":None,"topics":[],"native_id":"released-id"}
        out.append(replace(src,urls=(url,),records=(rec,),declared_empty=False))
    return tuple(out)

def official_fixture(*,release=False):
    b=boundary_fixture()
    # Official response includes declared option color; acquire/review this
    # exact schema before creating a plan. No post-plan schema mutation.
    for t in b.targets:
        for p in t.source["properties"].values():
            if p["type"] in ("select","multi_select"):
                for op in p[p["type"]]["options"]:op["color"]="default"
    sources=release_sources() if release else source_fixtures.assembled_sources()
    registry={(s.source,r["canonical_url"]):str(uuid5(NAMESPACE_URL,r["canonical_url"]))
              for s in sources for r in s.records if r["native_id"] is None}
    one=hp.HubRead(uid(901),source_fixture(),sources,b)
    two=replace(deepcopy(one),acquisition_id=uid(902))
    hosts=RELEASE_HOSTS if release else {}
    plan,report=hp.assemble(one,two,registry,NOW,extra_hosts=hosts)
    _,_,boundary_revision=hp.target_properties(b,NOW)
    authority=LocalSeedAuthority(plan["plan_digest"],plan["expected_revision"],True,hp.digest(boundary_revision),
                                extra_hosts=tuple(sorted(hosts.items())),extra_hosts_digest=hp.digest(hosts))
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
    def test_transport_plan_binding_checked_before_intent(self):
        previous=deepcopy(self.plan)
        row=previous["rows"][0]
        prop_id=previous["targets"][row["catalog"]]["properties"]["Language"]
        row["properties"][prop_id]={"rich_text":text("Synthetic old language")}
        sign(previous,row_index=0)
        self.assertNotEqual(previous["plan_digest"],self.plan["plan_digest"])
        self.assertEqual(previous["expected_revision"],self.plan["expected_revision"])
        self.assertEqual(previous["targets"],self.plan["targets"])
        stale=FixtureTransport(previous,self.boundary)
        with DurableLedger.create(self.path) as ledger:
            before=self.path.read_bytes()
            with self.assertRaises(hp.Blocked):
                self.run_fake(stale,ledger,execute=True)
            self.assertEqual(stale.read_calls,0)
            self.assertEqual(stale.create_calls,0)
            self.assertEqual(self.path.read_bytes(),before)
            self.assertIsNone(ledger.pending)
            self.assertEqual(ledger.receipts,{})
            self.assertIsNone(ledger.binding)
            # Recheck mutable synthetic transport identity at snapshot,
            # not only once in the adapter constructor.
            valid=FixtureTransport(self.plan,self.boundary)
            adapter=OfficialFixtureAdapter(self.plan,valid,ledger,self.authority,now=NOW)
            valid.plan_digest=previous["plan_digest"]
            with self.assertRaisesRegex(hp.Blocked,"synthetic plan/source/target revision drift"):
                _simulate_checked(self.plan,adapter,ledger,execute=True)
            self.assertEqual(valid.read_calls,0)
            self.assertEqual(valid.create_calls,0)
            self.assertEqual(self.path.read_bytes(),before)
            self.assertIsNone(ledger.pending)
            self.assertEqual(ledger.receipts,{})
            self.assertIsNone(ledger.binding)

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
    def test_refreshed_boundary_inventory_must_match_known_receipts(self):
        t=FixtureTransport(self.plan,self.boundary)
        with DurableLedger.create(self.path) as ledger:
            with self.assertRaises(hp.Blocked):
                self.run_fake(t,ledger,execute=True,event_fault=Fault("after_receipt","interrupt",1))
            self.assertEqual(len(ledger.receipts),1);self.assertIsNone(ledger.pending)
        # Model a refreshed, independently normalized query inventory.
        refreshed=[]
        for target in self.boundary.targets:
            rows=[{"object":"page","id":p["id"],"in_trash":p["in_trash"],"public_url":p["public_url"],
                   "parent":{"type":"data_source_id","data_source_id":target.source_id}}
                  for p in t.pages if p["parent"]["data_source_id"]==target.source_id]
            response={"object":"list","has_more":False,"next_cursor":None,"results":rows}
            refreshed.append(replace(target,pages=(hp.QueryPage(None,"all",response),)))
        boundary=replace(self.boundary,targets=tuple(refreshed))
        with DurableLedger.open(self.path) as ledger:
            before=self.path.read_bytes()
            foreign=deepcopy(boundary)
            populated=next(x for x in foreign.targets if x.pages[0].response["results"])
            samples=populated.pages[0].response["results"]
            samples.append(dict(samples[0],id=uid(9001)))
            denied=FixtureTransport(self.plan,foreign,pages=t.pages)
            with self.assertRaises(hp.Blocked):self.run_fake(denied,ledger,execute=True)
            self.assertEqual(denied.create_calls,0);self.assertEqual(self.path.read_bytes(),before)
            self.assertIsNone(ledger.pending);self.assertEqual(len(ledger.receipts),1)
            current=FixtureTransport(self.plan,boundary,pages=t.pages)
            result=self.run_fake(current,ledger,execute=True)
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

    def test_correct_parent_unknown_row_refused_before_any_dependent_inventory_read(self):
        t=FixtureTransport(self.plan,self.boundary)
        with DurableLedger.create(self.path) as ledger:
            with self.assertRaises(hp.Blocked):
                self.run_fake(t,ledger,execute=True,event_fault=Fault("after_receipt","interrupt",1))
        other=deepcopy(t.pages[0]);other["id"]=uid(404)
        # Place foreign page in second catalog; first known Projects page
        # must not be normalized before both inventory identities pass.
        target=self.plan["targets"]["Publications"]
        other["parent"]={"type":"data_source_id","database_id":target["database_id"],"data_source_id":target["source_id"]}
        t.pages.append(other)
        with DurableLedger.open(self.path) as ledger, patch.object(t,"request",wraps=t.request) as read:
            with self.assertRaises(hp.Blocked):self.run_fake(t,ledger,execute=True)
            paths=[args.args[1] for args in read.call_args_list]
            self.assertFalse(any("/properties/" in v or v==f"/blocks/{t.pages[0]['id']}/children" or v==f"/blocks/{other['id']}/children" for v in paths))
            self.assertEqual(len(ledger.receipts),1)
            self.assertIsNone(ledger.pending)

    def test_reviewed_nonempty_release_host_authority(self):
        plan,b,auth=official_fixture(release=True)
        t=FixtureTransport(plan,b)
        with DurableLedger.create(self.path) as ledger:
            with self.assertRaises(hp.Blocked):
                simulate_official_seed(plan,t,ledger,replace(auth,extra_hosts_digest=None),now=NOW,execute=True)
            self.assertEqual(t.create_calls,0)
            no_hosts=replace(auth,extra_hosts=(),extra_hosts_digest=None)
            with self.assertRaises(hp.Blocked):
                simulate_official_seed(plan,t,ledger,no_hosts,now=NOW,execute=True)
            self.assertEqual(t.create_calls,0);self.assertIsNone(ledger.pending)
            final=simulate_official_seed(plan,t,ledger,auth,now=NOW,execute=True)
            self.assertEqual(final["confirmed"],59)
        # Existing owned rows with either absent or incorrect reviewed host
        # authority cannot normalize; accepted only by exact allowed mapping.
        for narrowed in ({}, {"Books":("other.example.test",),"Research":RELEASE_HOSTS["Research"]}):
            wrong=replace(auth,extra_hosts=tuple(sorted(narrowed.items())),extra_hosts_digest=hp.digest(narrowed))
            with DurableLedger.open(self.path) as ledger:
                with self.assertRaises(hp.Blocked):
                    simulate_official_seed(plan,FixtureTransport(plan,b,pages=t.pages),ledger,wrong,now=NOW)
        with DurableLedger.open(self.path) as ledger:
            repeat=simulate_official_seed(plan,FixtureTransport(plan,b,pages=t.pages),ledger,auth,now=NOW)
            self.assertEqual(repeat["confirmed"],59)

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
