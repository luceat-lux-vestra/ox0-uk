import copy,json,unittest
from dataclasses import replace
from datetime import datetime,timedelta,timezone
from uuid import UUID,uuid5,NAMESPACE_URL
import hub_projection as h

NOW=datetime(2026,12,23,19,40,tzinfo=timezone.utc)
def uid(n):return str(UUID(int=n))
def repo(i,name,*,fork=False,archived=False,disabled=False,lang="Rust"):
    return {"id":i,"name":name,"full_name":f"{h.OWNER}/{name}",
            "html_url":f"https://github.com/{h.OWNER}/{name}","private":False,"visibility":"public",
            "fork":fork,"archived":archived,"disabled":disabled,"language":lang}

def source_fixture():
    records=tuple(repo(i,f"fixture-project-{i}",fork=i==13,lang=None if i==1 else "Rust")
                  for i in range(1,14))+(repo(20,"unselected-fork",fork=True),
                          repo(21,"archived",archived=True),repo(22,"not-in-portfolio"))
    refs=tuple(r["full_name"] for r in records if r["id"]!=22)+(f"{h.OWNER}/private-unreturned-fixture",)
    return h.ProjectRead(NOW,True,True,True,refs,records,frozenset({13}),frozenset(range(1,14)))

def publications_fixture():
    registry={};reads=[]
    for src,n in (("Blog",19),("EK",21),("R2A",4),("Books",0),("Research",0)):
        rec=[]
        for i in range(n):
            domain=next(iter(h.KNOWN_HOSTS[src]))
            u=f"https://{domain}/fixture-post-{i}"
            rec.append({"source":src,"canonical_url":u,"title":f"Public fixture {i}",
                        "kind":sorted(h.SOURCE_KINDS[src])[0],"language":"en" if i%2 else "ko",
                        "published":"2026-12-01T00:00:00Z","revised":"2026-12-02T00:00:00Z",
                        "topics":("public-topic",),"native_id":f"{i+1:024x}" if src=="Blog" else None})
            if src!="Blog":registry[(src,u)]=str(uuid5(NAMESPACE_URL,u))
        reads.append(h.PublicationRead(src,NOW,True,True,tuple(r["canonical_url"] for r in rec),tuple(rec),
                                      h.digest([src,rec]),n==0))
    return tuple(reads),registry

def empty_page(status=True):
    base={"object":"list","has_more":False,"next_cursor":None,"results":[]}
    if status:base["request_status"]={"type":"complete"}
    return h.QueryPage(None,"all",base)

def boundary_fixture():
    landing=uid(1)
    targets=[];children=[]
    for i,name in enumerate(("Projects","Publications"),start=1):
        db,source=uid(10*i),uid(10*i+1)
        schema=h.PROJECT_SCHEMA if name=="Projects" else h.PUBLICATION_SCHEMA
        props={}
        for j,(k,v) in enumerate(schema.items()):
            item={"id":f"fixture-{i}-{j}","type":v}
            if v in ("select","multi_select"):
                choices=(h.PROJECT_KINDS if name=="Projects" else
                         h.SOURCES if k=="Source" else h.PUBLICATION_KINDS if k=="Kind" else {"public-topic"})
                item[v]={"options":[{"name":x,"id":f"fixture-op-{i}-{j}-{n}"} for n,x in enumerate(sorted(choices))]}
            props[k]=item
        targets.append(h.TargetRead(name,db,source,
                     {"object":"database","id":db,"parent":{"type":"page_id","page_id":landing},
                      "data_sources":[{"id":source}],"public_url":None,"in_trash":False},
                     {"object":"data_source","id":source,"parent":{"type":"database_id","database_id":db},
                      "properties":props,"in_trash":False},(empty_page(),)))
        children.append({"object":"block","id":db,"type":"child_database","in_trash":False})
    children.append({"object":"block","id":uid(30),"type":"paragraph","in_trash":False,"has_children":False,
                     "paragraph":{"rich_text":[{"text":{"content":"Public navigation only"}}]}})
    return h.BoundaryRead(NOW,landing,{"object":"page","id":landing,
                       "parent":{"type":"workspace","workspace":True},"public_url":None,"is_archived":False,"in_trash":False},
                      True,tuple(children),True,True,True,True,
                      frozenset(c["id"] for c in children),tuple(targets))

def hub_fixture():
    pub,reg=publications_fixture()
    first=h.HubRead(uid(101),source_fixture(),pub,boundary_fixture())
    second=replace(copy.deepcopy(first),acquisition_id=uid(102))
    return first,second,reg

class AssembleTests(unittest.TestCase):
    def setUp(self):
        self.first,self.second,self.registry=hub_fixture()
    def plan(self,a=None,b=None,registry=None):
        return h.assemble(a or self.first,b or self.second,self.registry if registry is None else registry,NOW)
    def block_both(self,x):
        y=replace(copy.deepcopy(x),acquisition_id=uid(103))
        with self.assertRaises(h.Blocked):
            self.plan(x,y)
    def test_exact_private_57_planned_rows_no_leak(self):
        p,r=self.plan()
        self.assertEqual(r["planned_rows"],57)
        self.assertEqual(r["projects"],{"eligible":13,"not_in_public_inventory":1,
                                      "fork_excluded":1,"other_ineligible":1})
        self.assertEqual(r["publications"],{"Blog":19,"EK":21,"R2A":4,"Books":0,"Research":0})
        self.assertEqual(r["writes"],0);self.assertFalse(r["publish"])
        self.assertNotIn("private-unreturned",json.dumps(p));self.assertNotIn("not-in-portfolio",json.dumps(p))
        self.assertEqual(p["plan_digest"],h.digest({k:v for k,v in p.items() if k!="plan_digest"}))
        for row in p["rows"]:
            self.assertEqual(set(row["properties"]),set(p["targets"][row["catalog"]]["properties"].values()))
            self.assertEqual(row["digest"],h.digest(row["properties"]))
    def test_registry_unicode_and_trailing_slash_aliases_share_stable_identity(self):
        ek=next(p for p in self.first.publications if p.source=="EK")
        original=ek.records[0]["canonical_url"]
        iri="https://ek.ox0.uk/concepts/한글"
        uri=h.canonical_public_url(iri,h.KNOWN_HOSTS["EK"])
        reg=dict(self.registry);stable=reg.pop(("EK",original))
        changed=replace(ek,urls=(uri,*ek.urls[1:]),
                        records=(dict(ek.records[0],canonical_url=uri),*ek.records[1:]),
                        evidence_digest=h.digest("unicode fixture"))
        def replace_source(read):
            return replace(read,publications=tuple(changed if p.source=="EK" else p for p in read.publications))
        a,b=replace_source(self.first),replace_source(self.second)
        literal={**reg,("EK",iri):stable}
        escaped={**reg,("EK",uri):stable}
        trailing={**reg,("EK",uri+"/"):stable}
        plan,_=h.assemble(a,b,literal,NOW)
        self.assertEqual(plan,h.assemble(a,b,escaped,NOW)[0])
        self.assertEqual(plan,h.assemble(a,b,trailing,NOW)[0])
        rows,_,_=h.publication_rows(a.publications,literal,NOW)
        self.assertEqual(rows["EK:registry:"+stable]["Canonical URL"],uri)
        for alias in ({**literal,("EK",uri):stable},{**escaped,("EK",uri+"/"):uid(999)}):
            with self.assertRaisesRegex(h.Blocked,"duplicate canonical registry URL"):
                h.assemble(a,b,alias,NOW)
    def test_registry_release_hosts_not_inferred_from_keys(self):
        books=next(p for p in self.first.publications if p.source=="Books")
        iri="https://books.example.test/releases/한글"
        hosts={"Books":["books.example.test"]}
        uri=h.canonical_public_url(iri,hosts["Books"])
        stable=uid(980)
        record={"source":"Books","canonical_url":uri,"title":"Published fixture","kind":"Book",
                "language":"ko","published":None,"revised":None,"topics":(),"native_id":None}
        changed=replace(books,urls=(uri,),records=(record,),declared_empty=False,evidence_digest=h.digest(record))
        pubs=tuple(changed if p.source=="Books" else p for p in self.first.publications)
        reg={**self.registry,("Books",iri):stable}
        rows,_,_=h.publication_rows(pubs,reg,NOW,extra_hosts=hosts)
        self.assertEqual(rows["Books:registry:"+stable]["Canonical URL"],uri)
        with self.assertRaises(h.Blocked):h.publication_rows(pubs,reg,NOW)
        with self.assertRaises(h.Blocked):h.publication_rows(pubs,reg,NOW,extra_hosts={"Books":["other.example.test"]})
        with self.assertRaisesRegex(h.Blocked,"duplicate canonical registry URL"):
            h.publication_rows(pubs,{**reg,("Books",uri):stable},NOW,extra_hosts=hosts)
    def test_reviewed_release_host_authority_canonical_and_bound_to_revision(self):
        one={"Books":{"z.books.example.test","books.example.test"}}
        two={"Books":["books.example.test","z.books.example.test"]}
        self.assertEqual(h.reviewed_extra_hosts(one),h.reviewed_extra_hosts(two))
        self.assertEqual(h.reviewed_extra_hosts(None),{})
        for bad in (False,{"Blog":["blog.ox0.uk"]},{"Books":"books.example.test"},
                    {"Books":["books.example.test","books.example.test"]},
                    {"Books":["Books.example.test"]},{"Books":["*.example.test"]},
                    {"Books":["books.example.test:443"]},{"Books":["127.0.0.1"]}):
            with self.assertRaises(h.Blocked):h.reviewed_extra_hosts(bad)
        first,_=h.assemble(self.first,self.second,self.registry,NOW,extra_hosts=one)
        same,_=h.assemble(self.first,self.second,self.registry,NOW,extra_hosts=two)
        empty,_=h.assemble(self.first,self.second,self.registry,NOW)
        self.assertEqual(first,same)
        self.assertNotEqual(first["expected_revision"],empty["expected_revision"])
        self.assertEqual(first["rows"],empty["rows"])
    def test_deterministic_order_and_second_receipt(self):
        p,_=self.plan()
        a=replace(self.first,projects=replace(self.first.projects,public_repos=tuple(reversed(self.first.projects.public_repos)),
                                              ep_refs=tuple(reversed(self.first.projects.ep_refs))),
                  publications=tuple(reversed(self.first.publications)))
        q,_=self.plan(a,self.second)
        self.assertEqual(p,q)
        with self.assertRaisesRegex(h.Blocked,"distinct acquisition"):
            self.plan(self.first,self.first)
    def test_public_disappearance_private_or_unexpected_fork(self):
        p=self.first.projects
        for changed in (replace(p,public_repos=p.public_repos[1:]),
                        replace(p,anonymous=False),
                        replace(p,maintained_fork_ids=frozenset()),
                        replace(p,public_repos=(dict(p.public_repos[0],private=True),)+p.public_repos[1:])):
            self.block_both(replace(self.first,projects=changed))
    def test_duplicate_membership_public_inventory(self):
        p=self.first.projects
        for changed in (replace(p,ep_refs=p.ep_refs+(p.ep_refs[0],)),
                        replace(p,public_repos=p.public_repos+(p.public_repos[0],))):
            self.block_both(replace(self.first,projects=changed))
    def test_stale_future_or_revision_drift(self):
        p=self.first.projects
        for stamp in (NOW-timedelta(minutes=6),NOW+timedelta(seconds=1)):
            self.block_both(replace(self.first,projects=replace(p,captured_at=stamp)))
        changed=replace(self.first.publications[0],evidence_digest=h.digest("different evidence"))
        with self.assertRaisesRegex(h.Blocked,"snapshot changed"):
            self.plan(b=replace(self.second,publications=(changed,*self.second.publications[1:])))
    def test_source_missing_incomplete_private_malformed_empty(self):
        pub=self.first.publications
        for changed in (pub[:-1],
                        (replace(pub[0],complete=False),*pub[1:]),
                        (replace(pub[0],anonymous=False),*pub[1:]),
                        (replace(pub[0],records=pub[0].records[:-1]),*pub[1:]),
                        (replace(pub[0],urls=(),records=(),declared_empty=True),*pub[1:]),
                        (*pub[:-1],replace(pub[-1],declared_empty=False))):
            self.block_both(replace(self.first,publications=changed))
    def test_native_key_and_registry_duplicates(self):
        pub=self.first.publications
        b=pub[0];x=dict(b.records[1],native_id=b.records[0]["native_id"])
        self.block_both(replace(self.first,publications=(replace(b,records=(b.records[0],x,*b.records[2:])),*pub[1:])))
        with self.assertRaises(h.Blocked):
            self.plan(registry={})
    def test_invalid_canonical_date_or_extra_metadata(self):
        pub=self.first.publications
        for x in (dict(pub[0].records[0],canonical_url="https://evil.example.test/article"),
                  dict(pub[0].records[0],revised="2025-01-01T00:00:00Z"),
                  dict(pub[0].records[0],published="2026-12-01"),
                  dict(pub[0].records[0],private_body="must not leak")):
            self.block_both(replace(self.first,publications=(replace(pub[0],records=(x,*pub[0].records[1:])),*pub[1:])))
    def test_fractional_publication_dates_and_required_metadata(self):
        self.assertNotEqual(h.exact_public_date("2026-12-01T00:00:00.1Z"),
                            h.exact_public_date("2026-12-01T00:00:00.5Z"))
        pub=self.first.publications
        for change in (dict(pub[0].records[0],published=""),
                       dict(pub[0].records[0],native_id="unverified-human-readable-name"),
                       dict(pub[0].records[0],published="2026-12-01T00:00:00.5Z",
                            revised="2026-12-01T00:00:00.1Z")):
            self.block_both(replace(self.first,publications=(replace(pub[0],records=(change,*pub[0].records[1:])),*pub[1:])))
    def test_core_rejects_encoded_ascii_alias_and_dedups_unicode(self):
        hosts={"blog.ox0.uk"}
        with self.assertRaises(h.Blocked):
            h.canonical_public_url("https://blog.ox0.uk/%66ixture",hosts)
        self.assertEqual(h.canonical_public_url("https://blog.ox0.uk/한글/",hosts),
                         h.canonical_public_url("https://blog.ox0.uk/%ED%95%9C%EA%B8%80",hosts))

    def test_encoded_public_url_bound_and_round_trip(self):
        hosts={"ek.ox0.uk"}
        literal="https://ek.ox0.uk/"+"한"*219+"a"*11
        canonical=h.canonical_public_url(literal,hosts)
        self.assertEqual(len(canonical),2000)
        self.assertEqual(h.canonical_public_url(canonical,hosts),canonical)
        with self.assertRaises(h.Blocked):
            h.canonical_public_url(literal+"a",hosts)

    def test_root_ancestry_or_sharing_or_child_block(self):
        b=self.first.boundary
        for x in (replace(b,private_sharing_attested=False),replace(b,sole_writer_attested=False),
                  replace(b,complete_children=False),replace(b,new_draft_attested=False),
                  replace(b,landing=dict(b.landing,public_url="https://published.example")),
                  replace(b,children=b.children+(dict(b.children[-1],id=uid(65),type="child_page"),))):
            self.block_both(replace(self.first,boundary=x))
    def test_landing_archive_and_trash_observations_required(self):
        b=self.first.boundary
        for field in ("is_archived","in_trash"):
            for value in (True,None,0):
                self.block_both(replace(self.first,boundary=replace(b,landing=dict(b.landing,**{field:value}))))
            missing=dict(b.landing);missing.pop(field)
            self.block_both(replace(self.first,boundary=replace(b,landing=missing)))
    def test_revised_approved_paragraph_drift_detected(self):
        b=copy.deepcopy(self.second.boundary)
        b.children[-1]["paragraph"]["rich_text"][0]["text"]["content"]="Changed public paragraph"
        with self.assertRaisesRegex(h.Blocked,"snapshot changed"):
            self.plan(b=replace(self.second,boundary=b))
    def test_missing_catalog_or_wrong_parent_or_schema(self):
        b=self.first.boundary
        self.block_both(replace(self.first,boundary=replace(b,targets=b.targets[:1])))
        t=b.targets[0]
        bad=replace(t,source=dict(t.source,parent={"type":"database_id","database_id":uid(99)}))
        self.block_both(replace(self.first,boundary=replace(b,targets=(bad,b.targets[1]))))
        t=copy.deepcopy(t);t.source["properties"]["Private Quota"]={"id":"unexpected","type":"rich_text"}
        self.block_both(replace(self.first,boundary=replace(b,targets=(t,b.targets[1]))))
    def test_exact_option_ids_and_unapproved_topics(self):
        b=copy.deepcopy(self.first.boundary);t=b.targets[0]
        opts=t.source["properties"]["Kind"]["select"]["options"]
        opts[1]["id"]=opts[0]["id"]
        self.block_both(replace(self.first,boundary=b))
        b=copy.deepcopy(self.first.boundary)
        b.targets[1].source["properties"]["Topics"]["multi_select"]["options"]=[]
        self.block_both(replace(self.first,boundary=b))
    def test_incomplete_query_archive_or_nonempty_never_adopt(self):
        b=self.first.boundary;t=b.targets[0]
        base=empty_page()
        nonempty=h.QueryPage(None,"all",dict(base.response,results=[
            {"object":"page","id":uid(80),"parent":{"type":"data_source_id","data_source_id":t.source_id},
             "public_url":None,"in_trash":False}]))
        for page in (replace(base,archive_status="active"),replace(base,response=dict(base.response,has_more=True,next_cursor="next")),
                     replace(base,response=dict(base.response,request_status={"type":"incomplete"})),nonempty):
            x=replace(t,pages=(page,))
            self.block_both(replace(self.first,boundary=replace(b,targets=(x,b.targets[1]))))
    def test_page_bound_and_duplicate_readback(self):
        pid=uid(11)
        row={"object":"page","id":uid(88),"parent":{"type":"data_source_id","data_source_id":pid},
             "public_url":None,"in_trash":False}
        q1=h.QueryPage(None,"all",{"object":"list","has_more":True,"next_cursor":"next","results":[row]})
        q2=h.QueryPage("next","all",{"object":"list","has_more":False,"next_cursor":None,"results":[row]})
        with self.assertRaises(h.Blocked):h.verified_pages((q1,q2),pid,25,must_empty=False)
        q2=replace(q2,response=dict(q2.response,results=[dict(row,id=uid(89))]))
        self.assertEqual(len(h.verified_pages((q1,q2),pid,25,must_empty=False)),2)
if __name__=="__main__":unittest.main()
