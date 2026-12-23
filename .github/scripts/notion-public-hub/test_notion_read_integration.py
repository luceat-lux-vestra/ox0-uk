"""Synthetic tests of real protected-client contract; no network or secrets."""
from dataclasses import replace
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit,parse_qs
from unittest import TestCase,main

import hub_projection as h
from durable_ledger import DurableLedger
from fake_seed_protocol import row_intent,Receipt
from official_fixture_adapter import FixtureTransport,page_properties
from notion_response import options_from_source
from test_official_fixture_adapter import official_fixture
from test_hub_projection import NOW,uid
from notion_read_integration import (reviewed_scope, root_block_digest, ReviewedRun, inspect_scoped,
                                    _property_segment, ENVIRONMENT, REPOSITORY, OWNER_ID, VERSION)

class ExistingContractFixture:
    """Adapts recorded official-shaped fixtures to existing #5 call signature."""
    def __init__(self,transport,mutate=None):
        self.transport=transport
        self.calls=[]
        self.mutate=mutate
    def __call__(self,method,path,body=None):
        self.calls.append((method,path,body))
        parts=urlsplit(path)
        assert not parts.scheme and not parts.netloc and not parts.fragment
        assert method=="GET" or (method=="POST" and parts.path.endswith("/query"))
        params={k:v[0] for k,v in parse_qs(parts.query,strict_parsing=True).items()}
        if "page_size" in params:params["page_size"]=int(params["page_size"])
        response=self.transport.request(method,parts.path,params=params,body=body)
        if self.mutate:response=self.mutate(method,parts.path,response)
        return response

class ProtectedReaderIntegrationTests(TestCase):
    def setUp(self):
        self.plan,self.boundary,_=official_fixture()
        children=[]
        for block in self.boundary.children:
            b=deepcopy(block)
            if b["type"]=="child_database":b["child_database"]={"title":"Reviewed public catalog"}
            children.append(b)
        self.boundary=replace(self.boundary,children=tuple(children))
        self.roots={b["id"]:root_block_digest(b) for b in children}
        self.options={t.name:options_from_source(self.plan["targets"][t.name],t.source) for t in self.boundary.targets}
        self.option_digest=h.digest(self.options)
        self.empty=reviewed_scope(self.plan["targets"],self.roots,self.option_digest)
        self.temp=TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"ledger.db"

    def make_run(self,scope):
        head="a"*40
        return ReviewedRun(REPOSITORY,OWNER_ID,OWNER_ID,"workflow_dispatch","refs/heads/main",
                           head,head,head,True,ENVIRONMENT,True,1,VERSION,scope.digest)
    def client(self,pages=(),mutate=None):
        return ExistingContractFixture(FixtureTransport(self.plan,self.boundary,pages=pages),mutate)
    def inspect(self,c,s=None,run=None,**kw):
        s=self.empty if s is None else s
        return inspect_scoped(c,s,self.make_run(s) if run is None else run,
                              enabled=True,now=lambda:NOW,monotonic=lambda:0,**kw)
    def inspect_owned(self,c,s,ledger):
        return self.inspect(c,s,prior_plan=self.plan,ledger=ledger)
    def known(self,ledger):
        rows=[]
        for catalog in ("Projects","Publications"):
            row=next(x for x in self.plan["rows"] if x["catalog"]==catalog)
            t=self.plan["targets"][catalog];pid=uid(800+len(rows))
            intent=row_intent(self.plan,row);ledger.write_intent(intent);ledger.write_receipt(Receipt(intent,pid))
            rows.append({"object":"page","id":pid,
                         "parent":{"type":"data_source_id","data_source_id":t["source_id"],"database_id":t["database_id"]},
                         "is_archived":False,"in_trash":False,"public_url":None,
                         "properties":page_properties(t,self.options[catalog],row["properties"])})
        scope=reviewed_scope(self.plan["targets"],self.roots,self.option_digest,
                             prior_plan=self.plan,ledger=ledger)
        return scope,rows
    def test_inert_default_no_transport_and_approved_gate(self):
        c=self.client()
        self.assertIsNone(inspect_scoped(c,None,None));self.assertEqual(c.calls,[])
        r=self.make_run(self.empty)
        for changed in (replace(r,environment_approval_verified=False),replace(r,event="pull_request"),
                        replace(r,actor_id="other"),replace(r,protected_ref=False),
                        replace(r,verified_current_main="b"*40),replace(r,run_attempt=2),
                        replace(r,scope_digest="0"*64),replace(r,environment="other")):
            with self.assertRaises(h.Blocked):self.inspect(c,run=changed)
        self.assertEqual(c.calls,[])
    def test_real_contract_approved_empty_draft_read_only(self):
        c=self.client();obs=self.inspect(c)
        self.assertEqual(len(c.calls),8)
        self.assertEqual(obs.scope_digest,self.empty.digest)
        self.assertFalse(obs.sharing_verified);self.assertEqual(obs.writes,0)
        self.assertEqual(obs.normalized_pages,())
        self.assertEqual(sum(method=="POST" for method,_,_ in c.calls),2)
        for method,path,body in c.calls:
            if method=="POST":
                self.assertTrue(path.endswith("/query"))
                self.assertEqual(body["archive_status"],"all")
        self.assertEqual(c.transport.create_calls,0)
    def test_known_ledger_receipts_normalize_query_and_independent_get(self):
        with DurableLedger.create(self.path) as ledger:
            s,pages=self.known(ledger)
            before=self.path.read_bytes()
            c=self.client(pages);obs=self.inspect_owned(c,s,ledger)
            self.assertEqual(len(obs.normalized_pages),2)
            self.assertTrue(all(p.complete_properties_verified and p.children_empty_verified for p in obs.normalized_pages))
            self.assertEqual(self.path.read_bytes(),before)
            self.assertEqual(c.transport.create_calls,0)
            for pg in pages:
                self.assertIn(("GET","/pages/"+pg["id"],None),c.calls)
    def test_unknown_foreign_or_missing_row_blocks_before_dependent_reads(self):
        with DurableLedger.create(self.path) as ledger:
            s,pages=self.known(ledger)
            for candidate in ([*pages,{**pages[0],"id":uid(999)}],pages[:1],
                              [{**pages[0],"parent":pages[1]["parent"]},pages[1]]):
                c=self.client(candidate)
                with self.assertRaises(h.Blocked):self.inspect_owned(c,s,ledger)
                self.assertTrue(all("/properties/" not in path and path not in
                                    {"/pages/"+p["id"] for p in pages} for _,path,_ in c.calls))
                self.assertEqual(c.transport.create_calls,0)
    def test_stale_scope_and_drift_before_dependent_reads(self):
        with DurableLedger.create(self.path) as ledger:
            s,pages=self.known(ledger)
            c=self.client(pages)
            s.targets["Projects"]["properties"]["Name"]="drifted"
            with self.assertRaises(h.Blocked):self.inspect_owned(c,s,ledger)
            self.assertEqual(c.calls,[])
        for kind in ("block","option","cursor","partial"):
            def mutate(method,path,result):
                if kind=="block" and "blocks/" in path and result.get("results"):
                    result["results"][-1]["paragraph"]["rich_text"][0]["text"]["content"]="changed"
                if kind=="option" and path.startswith("/data_sources/") and method=="GET":
                    result["properties"]["Kind"]["select"]["options"][0]["color"]="green"
                if path.endswith("/query"):
                    if kind=="cursor":result.pop("next_cursor",None)
                    if kind=="partial":result["request_status"]={"type":"incomplete","incomplete_reason":"limit"}
                return result
            c=self.client(mutate=mutate)
            with self.assertRaises(h.Blocked):self.inspect(c)
            self.assertEqual(c.transport.create_calls,0)
    def test_independent_get_wrong_parent_and_property_read_mismatch(self):
        with DurableLedger.create(self.path) as ledger:
            s,pages=self.known(ledger)
            for kind in ("ancestry","values"):
                def mutate(method,path,result):
                    if path=="/pages/"+pages[0]["id"]:
                        if kind=="ancestry":result["parent"]["database_id"]=uid(999)
                        else:result["properties"]["Name"]["title"][0]["plain_text"]="mismatch"
                    return result
                c=self.client(pages,mutate)
                with self.assertRaises(h.Blocked):self.inspect_owned(c,s,ledger)
                self.assertEqual(c.transport.create_calls,0)
                if kind=="ancestry":self.assertTrue(all("/properties/" not in path for _,path,_ in c.calls))
    def test_live_ledger_state_required_and_stale_pending_scope_refused(self):
        with DurableLedger.create(self.path) as ledger:
            s,pages=self.known(ledger)
            c=self.client(pages)
            with self.assertRaises(h.Blocked):self.inspect(c,s)
            self.assertEqual(c.calls,[])
            another=next(r for r in self.plan["rows"] if row_intent(self.plan,r) not in [v.intent for v in ledger.receipts.values()])
            ledger.write_intent(row_intent(self.plan,another))
            with self.assertRaises(h.Blocked):self.inspect_owned(c,s,ledger)
            self.assertEqual(c.calls,[])
    def test_ledger_changes_during_read_stop_after_first_response(self):
        with DurableLedger.create(self.path) as ledger:
            s,pages=self.known(ledger)
            another=next(r for r in self.plan["rows"] if row_intent(self.plan,r) not in [v.intent for v in ledger.receipts.values()])
            def mutate(method,path,result):
                ledger.write_intent(row_intent(self.plan,another));return result
            c=self.client(pages,mutate)
            with self.assertRaises(h.Blocked):self.inspect_owned(c,s,ledger)
            self.assertEqual(len(c.calls),1)
    def test_decoded_property_alias_refused_at_scope_preflight(self):
        targets=deepcopy(self.plan["targets"])
        targets["Projects"]["properties"]["Name"]="A"
        targets["Projects"]["properties"]["Language"]="%41"
        with self.assertRaises(h.Blocked):reviewed_scope(targets,self.roots,self.option_digest)
    def test_query_and_get_visibility_proof_before_dependent_reads(self):
        with DurableLedger.create(self.path) as ledger:
            s,pages=self.known(ledger)
            for mode in ("query_public","get_public","get_trash","get_archived"):
                def mutate(method,path,result):
                    if mode=="query_public" and path.endswith("/query") and result["results"]:
                        result["results"][0]["public_url"]="https://example.test/p"
                    if path=="/pages/"+pages[0]["id"]:
                        if mode=="get_public":result["public_url"]="https://example.test/p"
                        if mode=="get_trash":result["in_trash"]=True
                        if mode=="get_archived":result["is_archived"]=True
                    return result
                c=self.client(pages,mutate)
                with self.assertRaises(h.Blocked):self.inspect_owned(c,s,ledger)
                self.assertTrue(all("/properties/" not in path for _,path,_ in c.calls))
                if mode=="query_public":self.assertTrue(all(path!="/pages/"+pages[0]["id"] for _,path,_ in c.calls))
    def test_pending_ledger_stops_before_scope_qualification(self):
        with DurableLedger.create(self.path) as ledger:
            ledger.write_intent(row_intent(self.plan,self.plan["rows"][0]))
            with self.assertRaises(h.Blocked):
                reviewed_scope(self.plan["targets"],self.roots,self.option_digest,prior_plan=self.plan,ledger=ledger)
    def test_malformed_property_segment_refuses_path_escape(self):
        for prop in (".","..","%2e%2e","bad%","bad%2fescape","bad%5cescape","%252f","bad%3F","bad%23"):
            with self.assertRaises(h.Blocked):_property_segment(prop)
        self.assertEqual(_property_segment("A%5BB%5D"),"A%5BB%5D")
        self.assertEqual(_property_segment("p:4"),"p%3A4")
    def test_transport_error_sanitized_and_no_retry(self):
        calls=[]
        def bad(*args):
            calls.append(args);raise RuntimeError("private transport diagnostic")
        with self.assertRaises(h.Blocked) as err:self.inspect(bad)
        self.assertEqual(str(err.exception),"protected read request failed");self.assertEqual(len(calls),1)

if __name__=="__main__":main()
