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
                                    _property_segment, _ScopedReader, plan_read_budget, _scope_digest,
                                    MAX_REQUESTS, MAX_SECONDS, ENVIRONMENT, REPOSITORY, OWNER_ID, VERSION)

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
        parsed=parse_qs(parts.query,strict_parsing=True)
        filters=parsed.pop("filter_properties",None)
        params={k:v[0] for k,v in parsed.items()}
        if "page_size" in params:params["page_size"]=int(params["page_size"])
        response=self.transport.request(method,parts.path,params=params,body=body)
        # The pinned API query default returns the title only; explicit
        # repeated filters select properties by reviewed logical name.
        rows=response.get("results",[]) if method=="POST" else [response]
        for row in rows:
            if row.get("object")=="page" and row.get("parent",{}).get("type")=="data_source_id":
                values=row["properties"]
                if method=="POST" or filters is not None:
                    row["properties"]={name:p for name,p in values.items()
                                       if (name in filters if filters is not None else p["type"]=="title")}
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
        self.roots=tuple((b["id"],root_block_digest(b)) for b in children)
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
    def known(self,ledger,*,release_hosts=None,publication_kind=None):
        rows=[]
        for catalog in ("Projects","Publications"):
            row=next(x for x in self.plan["rows"] if x["catalog"]==catalog and
                     (catalog!="Publications" or publication_kind is None or x["key"].startswith(publication_kind+":")))
            t=self.plan["targets"][catalog];pid=uid(800+len(rows))
            intent=row_intent(self.plan,row);ledger.write_intent(intent);ledger.write_receipt(Receipt(intent,pid))
            rows.append({"object":"page","id":pid,
                         "parent":{"type":"data_source_id","data_source_id":t["source_id"],"database_id":t["database_id"]},
                         "is_archived":False,"in_trash":False,"public_url":None,
                         "properties":page_properties(t,self.options[catalog],row["properties"])})
        scope=reviewed_scope(self.plan["targets"],self.roots,self.option_digest,
                             prior_plan=self.plan,ledger=ledger,extra_hosts=release_hosts)
        return scope,rows
    def plan_with_total_rows(self,total):
        from test_hub_projection import publications_fixture,source_fixture
        pubs,reg=publications_fixture()
        blog=next(p for p in pubs if p.source=="Blog")
        needed=total-13-sum(len(p.records) for p in pubs)
        assert needed>=0
        extra=tuple(dict(blog.records[0],canonical_url=f"https://blog.ox0.uk/extra-public-fixture-{i}",
                         native_id=f"{500+i:024x}") for i in range(needed))
        changed=replace(blog,records=(*blog.records,*extra),urls=(*blog.urls,*(x["canonical_url"] for x in extra)),
                        evidence_digest=h.digest(["additional fixture",total]))
        pubs=tuple(changed if p.source=="Blog" else p for p in pubs)
        first=h.HubRead(uid(861),source_fixture(),pubs,self.boundary)
        return h.assemble(first,replace(deepcopy(first),acquisition_id=uid(862)),reg,NOW)[0]

    def test_single_pass_capacity_floor_and_reservation(self):
        current=plan_read_budget(13,44)
        self.assertEqual((current.minimum_requests,current.reserved_requests,current.request_headroom),(236,293,207))
        largest=plan_read_budget(13,95)
        self.assertEqual((largest.minimum_requests,largest.reserved_requests,largest.request_headroom),(440,497,3))
        self.assertEqual((MAX_REQUESTS,MAX_SECONDS),(500,240))
        for projects,publications in ((13,96),(0,109),(25,1000),(True,0),(-1,0),(26,0),(0,1001)):
            with self.assertRaises(h.Blocked):plan_read_budget(projects,publications)

    def test_oversize_intended_plan_and_forged_scope_refused_before_transport(self):
        self.plan=self.plan_with_total_rows(109)
        with DurableLedger.create(self.path) as ledger:
            with self.assertRaisesRegex(h.Blocked,"single-pass read capacity exceeded"):
                reviewed_scope(self.plan["targets"],self.roots,self.option_digest,prior_plan=self.plan,ledger=ledger)
            self.assertIsNone(ledger.pending);self.assertEqual(ledger.receipts,{})
        # Even a shape-correct manually assembled scope with a recomputed
        # digest and synthetically declared lineage must fail admission,
        # before the client or any actual ledger operation is attempted.
        rows={"Projects":{},"Publications":{}}
        for i,row in enumerate(self.plan["rows"]):
            rows[row["catalog"]][uid(1000+i)]=row["properties"]
        forged=replace(self.empty,owned_rows=rows,ledger_plan_digest=self.plan["plan_digest"],ledger_state_digest="a"*64)
        forged=replace(forged,digest=_scope_digest(forged))
        c=self.client()
        with self.assertRaisesRegex(h.Blocked,"single-pass read capacity exceeded"):self.inspect(c,forged)
        self.assertEqual(c.calls,[])

    def test_largest_admitted_scope_reads_all_exact_owned_rows(self):
        self.plan=self.plan_with_total_rows(108)
        budget=plan_read_budget(13,95);pages=[]
        with DurableLedger.create(self.path) as ledger:
            for i,row in enumerate(self.plan["rows"]):
                catalog=row["catalog"];t=self.plan["targets"][catalog];pid=uid(1000+i)
                intent=row_intent(self.plan,row);ledger.write_intent(intent);ledger.write_receipt(Receipt(intent,pid))
                pages.append({"object":"page","id":pid,
                              "parent":{"type":"data_source_id","data_source_id":t["source_id"],"database_id":t["database_id"]},
                              "is_archived":False,"in_trash":False,"public_url":None,
                              "properties":page_properties(t,self.options[catalog],row["properties"])})
            s=reviewed_scope(self.plan["targets"],self.roots,self.option_digest,prior_plan=self.plan,ledger=ledger)
            before=self.path.read_bytes();c=self.client(pages)
            obs=self.inspect_owned(c,s,ledger)
            self.assertEqual(len(obs.normalized_pages),108)
            self.assertEqual(obs.requests,budget.minimum_requests)
            self.assertEqual({p.page_id for p in obs.normalized_pages},{p["id"] for p in pages})
            self.assertTrue(all(p.complete_properties_verified and p.children_empty_verified for p in obs.normalized_pages))
            self.assertEqual(self.path.read_bytes(),before)
            self.assertEqual(c.transport.create_calls,0)

    def test_runtime_request_deadline_guards_remain_fail_closed(self):
        calls=[]
        def accepted(*a):calls.append(a);return {"object":"page"}
        reader=_ScopedReader(accepted,self.empty,lambda:0,lambda:None)
        reader.count=MAX_REQUESTS
        with self.assertRaisesRegex(h.Blocked,"bounded read budget exhausted"):reader.root(self.boundary.landing_id)
        self.assertEqual(calls,[])
        samples=iter((0,0,MAX_SECONDS+1))
        reader=_ScopedReader(accepted,self.empty,lambda:next(samples),lambda:None)
        with self.assertRaisesRegex(h.Blocked,"read deadline"):reader.root(self.boundary.landing_id)
        self.assertEqual(calls,[])
        self.assertEqual(reader.count,0)
        samples=iter((0,0,MAX_SECONDS,MAX_SECONDS+1))
        reader=_ScopedReader(accepted,self.empty,lambda:next(samples),lambda:None)
        with self.assertRaisesRegex(h.Blocked,"read deadline"):reader.root(self.boundary.landing_id)
        self.assertEqual(len(calls),1)

    def test_complete_observation_respects_final_monotonic_budget(self):
        for final_time,accepted in ((MAX_SECONDS,True),(MAX_SECONDS+1,False)):
            with self.subTest(final_time=final_time):
                c=self.client()
                # One initial timestamp, three checks for each of eight
                # reads, then a final check after preparing the result.
                ticks=iter([0]*25+[final_time])
                def run():
                    return inspect_scoped(c,self.empty,self.make_run(self.empty),
                                          enabled=True,now=lambda:NOW,
                                          monotonic=lambda:next(ticks))
                if accepted:
                    self.assertEqual(run().requests,8)
                else:
                    with self.assertRaisesRegex(h.Blocked,"read deadline"):
                        run()
                self.assertEqual(next(ticks,None),None)
                self.assertEqual(len(c.calls),8)
                self.assertEqual(c.transport.create_calls,0)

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
                url=urlsplit(path)
                self.assertTrue(url.path.endswith("/query"))
                t=next(v for v in self.plan["targets"].values() if v["source_id"] in url.path)
                self.assertEqual(parse_qs(url.query)["filter_properties"],sorted(t["schema"]))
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
                matches=[path for method,path,body in c.calls if method=="GET" and
                         urlsplit(path).path=="/pages/"+pg["id"] and body is None]
                self.assertEqual(len(matches),1)
                self.assertEqual(parse_qs(urlsplit(matches[0]).query)["filter_properties"],sorted(pg["properties"]))
    def test_unknown_foreign_or_missing_row_blocks_before_dependent_reads(self):
        with DurableLedger.create(self.path) as ledger:
            s,pages=self.known(ledger)
            for candidate in ([*pages,{**pages[0],"id":uid(999)}],pages[:1],
                              [{**pages[0],"parent":pages[1]["parent"]},pages[1]]):
                c=self.client(candidate)
                with self.assertRaises(h.Blocked):self.inspect_owned(c,s,ledger)
                self.assertTrue(all("/properties/" not in path and urlsplit(path).path not in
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
    def test_landing_archive_and_trash_rejected_before_children(self):
        for field in ("is_archived","in_trash"):
            for value in (True,None,0,"missing"):
                def mutate(method,path,result):
                    if path=="/pages/"+self.boundary.landing_id:
                        if value=="missing":result.pop(field)
                        else:result[field]=value
                    return result
                c=self.client(mutate=mutate)
                with self.subTest(field=field,value=value),self.assertRaisesRegex(h.Blocked,"landing identity/archive"):
                    self.inspect(c)
                self.assertEqual(len(c.calls),1)
                self.assertEqual(c.transport.create_calls,0)
    def test_reviewed_root_order_and_digest_including_paginated_reordering(self):
        obs=self.inspect(self.client())
        self.assertEqual(obs.root_blocks_digest,h.digest(self.roots))
        changed=reviewed_scope(self.plan["targets"],tuple(reversed(self.roots)),self.option_digest)
        self.assertNotEqual(changed.digest,self.empty.digest)
        def reorder(method,path,result):
            if path.startswith("/blocks/"):result["results"].reverse()
            return result
        c=self.client(mutate=reorder)
        with self.assertRaises(h.Blocked):self.inspect(c)
        self.assertFalse(any(method=="POST" for method,_,_ in c.calls))
        # Simulate two bounded pages: same IDs/contents, changed order.
        block_rows=list(self.boundary.children)
        def read(method,path,body=None):
            if urlsplit(path).path=="/blocks/"+self.boundary.landing_id+"/children":
                cursor=parse_qs(urlsplit(path).query).get("start_cursor",[None])[0]
                rows=[block_rows[1]] if cursor is None else [block_rows[0],*block_rows[2:]]
                return {"object":"list","type":"block","block":{},"results":deepcopy(rows),
                        "has_more":cursor is None,"next_cursor":"second" if cursor is None else None}
            return self.client()(method,path,body)
        with self.assertRaises(h.Blocked):self.inspect(read)
    def test_filter_property_contract_continuity_on_next_query_page(self):
        t=self.plan["targets"]["Publications"];calls=[]
        def query(method,path,body):
            calls.append((method,path,body))
            return {"object":"list","type":"page_or_data_source","page_or_data_source":{},
                    "results":[],"has_more":len(calls)==1,"next_cursor":"second" if len(calls)==1 else None}
        reader=_ScopedReader(query,self.empty,lambda:0,lambda:None)
        reader.query(t,"Publications")
        self.assertEqual(len(calls),2)
        for method,path,body in calls:
            self.assertEqual(method,"POST")
            self.assertEqual(parse_qs(urlsplit(path).query)["filter_properties"],sorted(t["schema"]))
            self.assertEqual(body["archive_status"],"all")
        self.assertNotIn("start_cursor",calls[0][2]);self.assertEqual(calls[1][2]["start_cursor"],"second")
    def test_explicit_release_host_scope_for_owned_rows_and_changed_authority(self):
        from test_hub_projection import publications_fixture,source_fixture
        pubs,reg=publications_fixture()
        hosts={"Books":("books.example.test",),"Research":("research.example.test",)}
        release="https://books.example.test/released/book"
        record={"source":"Books","canonical_url":release,"title":"Reviewed release",
                "kind":"Book","language":"en","published":None,"revised":None,
                "topics":(),"native_id":"fixture-release"}
        pubs=tuple(replace(p,urls=(release,),records=(record,),declared_empty=False,
                           evidence_digest=h.digest(record)) if p.source=="Books" else p for p in pubs)
        first=h.HubRead(uid(861),source_fixture(),pubs,self.boundary)
        self.plan,_=h.assemble(first,replace(deepcopy(first),acquisition_id=uid(862)),reg,NOW,extra_hosts=hosts)
        with DurableLedger.create(self.path) as ledger:
            s,pages=self.known(ledger,release_hosts=hosts,publication_kind="Books")
            c=self.client(pages);obs=self.inspect_owned(c,s,ledger)
            self.assertEqual(len(obs.normalized_pages),2)
            drift=reviewed_scope(self.plan["targets"],self.roots,self.option_digest,prior_plan=self.plan,
                                 ledger=ledger,extra_hosts={"Books":["other.example.test"]})
            self.assertNotEqual(drift.digest,s.digest)
            c=self.client(pages)
            with self.assertRaises(h.Blocked):self.inspect(c,drift,run=self.make_run(s),prior_plan=self.plan,ledger=ledger)
            self.assertEqual(c.calls,[])
            for denied in ({},{"Books":["other.example.test"]}):
                missing=reviewed_scope(self.plan["targets"],self.roots,self.option_digest,prior_plan=self.plan,
                                      ledger=ledger,extra_hosts=denied)
                with self.assertRaises(h.Blocked):self.inspect_owned(self.client(pages),missing,ledger)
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
                if mode=="query_public":self.assertTrue(all(urlsplit(path).path!="/pages/"+pages[0]["id"] for _,path,_ in c.calls))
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
    def test_documented_opaque_property_id_preserved_in_reviewed_scope(self):
        documented="f%5C%5C%3Ap"
        self.assertEqual(_property_segment(documented),documented)
        targets=deepcopy(self.plan["targets"])
        targets["Projects"]["properties"]["Language"]=documented
        scope=reviewed_scope(targets,self.roots,self.option_digest)
        self.assertEqual(scope.targets["Projects"]["properties"]["Language"],documented)
        self.assertNotIn("\\",_property_segment(documented))

    def test_transport_error_sanitized_and_no_retry(self):
        calls=[]
        def bad(*args):
            calls.append(args);raise RuntimeError("private transport diagnostic")
        with self.assertRaises(h.Blocked) as err:self.inspect(bad)
        self.assertEqual(str(err.exception),"protected read request failed");self.assertEqual(len(calls),1)

if __name__=="__main__":main()
