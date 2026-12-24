"""Official-shaped Notion adapter integration with SYNTHETIC transport only.

No HTTP implementation, network, tokens, live authorization or actual API
writes. Request routes are exact relative API shapes exercised against local
fixture data. Future legitimate production transport/authority is separate.
"""
from copy import deepcopy
from dataclasses import dataclass,replace
from uuid import UUID
from datetime import datetime
import hub_projection as hp
from fake_seed_protocol import (FakePage,Fault,SimulatedInterruption,validate_plan,row_intent,
                                _simulate_checked)
from durable_ledger import DurableLedger
from notion_response import normalize_page,assert_matches,PropertyPage,options_from_source


@dataclass(frozen=True)
class LocalSeedAuthority:
    """Synthetic approval attestation, not live authorization."""
    plan_digest:str
    expected_revision:str
    owner_scope_attested:bool
    boundary_digest:str
    local_simulation_only:bool=True
    extra_hosts:tuple=()
    extra_hosts_digest:str|None=None


@dataclass(frozen=True)
class LocalCreatePermit:
    catalog:str
    properties:dict
    source_id:str
    plan_digest:str
    revision:str
    expected_ids:frozenset
    ordinal:int


def rich_fragment(content):
    return {"type":"text","text":{"content":content,"link":None},
            "annotations":{"bold":False,"italic":False,"strikethrough":False,"underline":False,
                           "code":False,"color":"default"},
            "plain_text":content,"href":None}


def page_properties(target, options, properties):
    """Create official-like synthetic response from reviewed create payload."""
    result={}
    for name,typ in target["schema"].items():
        pid=target["properties"][name];v=properties[pid][typ]
        if typ in ("title","rich_text"):
            value=[rich_fragment(x["text"]["content"]) for x in v]
        elif typ=="select":
            value=deepcopy(options[name][v["id"]])
        elif typ=="multi_select":
            value=[deepcopy(options[name][x["id"]]) for x in v]
        elif typ=="date":
            value=None if v is None else {"start":v["start"],"end":None,"time_zone":None}
        else:
            value=v
        result[name]={"id":pid,"type":typ,typ:value}
    return result


class FixtureTransport:
    """Exact bounded synthetic request router, no client hook/socket/URL."""
    def __init__(self,plan,boundary,*,pages=(),fault=None):
        validate_plan(plan)
        self.targets=deepcopy(plan["targets"])
        self.revision=plan["expected_revision"];self.plan_digest=plan["plan_digest"]
        self.boundary=deepcopy(boundary)
        self.catalogs={t.name:t for t in self.boundary.targets}
        self.pages=deepcopy(list(pages))
        self.read_calls=0;self.create_calls=0;self._next_id=200000
        hp.require(fault is None or fault in {"lost_ack","503_committed","malformed_ack",
                                              "wrong_readback","unknown_foreign_row"},
                   "unsupported synthetic transport fault")
        self.fault=fault;self.fault_used=False

    def by_source(self,sid):
        return next((k for k,t in self.targets.items() if t["source_id"]==sid),None)

    def page(self,pid):
        found=[p for p in self.pages if p["id"]==pid]
        hp.require(len(found)==1,"missing or ambiguous synthetic page")
        return found[0]

    @staticmethod
    def page_list(rows,params,*,typ=None,property_info=None):
        hp.require(isinstance(params,dict) and set(params)<={"page_size","start_cursor","archive_status"},
                   "unexpected synthetic read params")
        count=params.get("page_size")
        hp.require(type(count) is int and 1<=count<=100,"invalid fixture page limit")
        cursor=params.get("start_cursor")
        try:
            offset=0 if cursor is None else int(cursor.removeprefix("cursor-"))
            hp.require(cursor is None or cursor==f"cursor-{offset}" and 0<offset<len(rows),
                       "invalid fixture cursor")
        except (TypeError,ValueError,AttributeError):
            raise hp.Blocked("invalid fixture cursor") from None
        end=min(offset+count,len(rows));more=end<len(rows)
        result={"object":"list","results":deepcopy(rows[offset:end]),"has_more":more,
                "next_cursor":f"cursor-{end}" if more else None}
        if typ:
            result["type"]=typ
            if typ in {"block","page_or_data_source"}:result[typ]={}
        if property_info is not None:result["property_item"]=deepcopy(property_info)
        return result

    def allocate_id(self):
        while True:
            self._next_id+=1;pid=str(UUID(int=self._next_id))
            if pid not in {p["id"] for p in self.pages}:return pid

    def request(self,method,path,*,params=None,body=None,permit=None):
        """Relative routes only. POST query is a read; only pages create fake writes."""
        hp.require(method in {"GET","POST"} and isinstance(path,str)
                   and path.startswith("/") and not path.startswith("//") and
                   "?" not in path and "#" not in path and "://" not in path,
                   "unsupported fixture route")
        params={} if params is None else params
        if method=="POST" and path=="/pages":
            hp.require(type(permit) is LocalCreatePermit and not params,"synthetic create permit required")
            return self._create(body,permit)
        hp.require(permit is None,"incorrect synthetic read authorization")
        self.read_calls+=1
        b=self.boundary
        if method=="GET" and path==f"/pages/{b.landing_id}":
            hp.require(not params and body is None,"unexpected root read params")
            return deepcopy(b.landing)
        if method=="GET" and path==f"/blocks/{b.landing_id}/children":
            hp.require(body is None and "archive_status" not in params,"unexpected root child params")
            return self.page_list(list(b.children),params,typ="block")
        for name,t in self.catalogs.items():
            if method=="GET" and path==f"/databases/{t.database_id}":
                hp.require(not params and body is None,"unexpected database read params")
                return deepcopy(t.database)
            if method=="GET" and path==f"/data_sources/{t.source_id}":
                hp.require(not params and body is None,"unexpected schema read params")
                return deepcopy(t.source)
            if method=="POST" and path==f"/data_sources/{t.source_id}/query":
                hp.require(not params and isinstance(body,dict) and body.get("archive_status")=="all",
                           "exact archive-all query required")
                rows=[p for p in self.pages if p["parent"]["data_source_id"]==t.source_id]
                return self.page_list(rows,body,typ="page_or_data_source")
        if method=="GET":
            bits=path.split("/")
            if len(bits)==3 and bits[1]=="pages":
                hp.require(not params and body is None,"unexpected page read params")
                return deepcopy(self.page(bits[2]))
            if len(bits)==5 and bits[1]=="pages" and bits[3]=="properties":
                hp.require(body is None and "archive_status" not in params,"unexpected property read params")
                page=self.page(bits[2]);pid=bits[4]
                found=[p for p in page["properties"].values() if p["id"]==pid]
                hp.require(len(found)==1,"unknown synthetic property")
                p=found[0];typ=p["type"]
                hp.require(typ in {"title","rich_text"},"unexpected paginated property")
                rows=[{"object":"property_item","id":pid,"type":typ,typ:x} for x in p[typ]]
                return self.page_list(rows,params,typ="property_item",
                     property_info={"id":pid,"type":typ,typ:{},"next_url":None})
            if len(bits)==4 and bits[1]=="blocks" and bits[3]=="children":
                hp.require(body is None and "archive_status" not in params,"unexpected row child params")
                page=self.page(bits[2])
                # Fixture metadata rows have no content; foreign/manual
                # fixture may supply explicit children separately.
                return self.page_list(page.get("_fixture_children",[]),params,typ="block")
        raise hp.Blocked("route outside exact synthetic adapter scope")

    def _create(self,body,permit):
        t=self.targets.get(permit.catalog)
        hp.require(t is not None and permit.source_id==t["source_id"]
                   and permit.revision==self.revision and permit.plan_digest==self.plan_digest
                   and body=={"parent":{"data_source_id":t["source_id"]},"properties":permit.properties}
                   and {p["id"] for p in self.pages}==set(permit.expected_ids)
                   and len(self.pages)==len(permit.expected_ids),"synthetic create scope or membership drift")
        hp.require(self.boundary.private_sharing_attested is True and self.boundary.sole_writer_attested is True
                   and self.boundary.landing["public_url"] is None,"synthetic write target not approved draft")
        self.create_calls+=1
        options=options_from_source(t,self.catalogs[permit.catalog].source)
        page={"object":"page","id":self.allocate_id(),"is_archived":False,"in_trash":False,"public_url":None,
              "parent":{"type":"data_source_id","data_source_id":t["source_id"],"database_id":t["database_id"]},
              "properties":page_properties(t,options,permit.properties)}
        self.pages.append(page)
        if self.fault and not self.fault_used:
            self.fault_used=True
            if self.fault in {"lost_ack","503_committed"}:
                # No automatic GET/adoption or retry, even if provider might
                # have supplied a committed ID; pending ledger stays unresolved.
                raise SimulatedInterruption("synthetic write outcome uncertain; owner reconciliation")
            if self.fault=="malformed_ack":return {"object":"unknown"}
            if self.fault=="wrong_readback":
                # Ack looks valid, stored page differs on independent GET.
                ack=deepcopy(page)
                page["parent"]["database_id"]=str(UUID(int=999))
                return ack
            if self.fault=="unknown_foreign_row":
                other=deepcopy(page);other["id"]=self.allocate_id()
                self.pages.append(other)
        return deepcopy(page)


def _read_all(fetch,*,page_size=100,max_pages=20,expected_type=None):
    cursor=None;seen=set();pages=[]
    for _ in range(max_pages):
        hp.require(cursor not in seen,"cyclic synthetic cursor");seen.add(cursor)
        params={"page_size":page_size}
        if cursor is not None:params["start_cursor"]=cursor
        result=fetch(params)
        hp.require(isinstance(result,dict) and result.get("object")=="list"
                   and type(result.get("has_more")) is bool and isinstance(result.get("results"),list)
                   and len(result["results"])<=page_size and "next_cursor" in result,
                   "incomplete fixture envelope")
        if expected_type is not None:
            hp.require(result.get("type")==expected_type and isinstance(result.get(expected_type),dict),
                       "unexpected fixture list descriptor")
        if "request_status" in result:
            st=result["request_status"]
            hp.require(isinstance(st,dict) and st.get("type")=="complete"
                       and st.get("incomplete_reason") is None,"incomplete fixture inventory")
        pages.append(PropertyPage(cursor,result))
        next_cursor=result.get("next_cursor")
        if not result["has_more"]:
            hp.require(next_cursor is None,"invalid fixture cursor termination")
            return tuple(pages)
        hp.require(isinstance(next_cursor,str) and 0<len(next_cursor)<=512
                   and all(ord(c)>=32 and ord(c)!=127 for c in next_cursor),
                   "missing/invalid fixture next cursor")
        cursor=next_cursor
    raise hp.Blocked("fixture pagination over bound")


def checked_page_id(raw,target):
    hp.require(isinstance(raw,dict) and raw.get("object")=="page"
               and raw.get("parent")=={"type":"data_source_id","data_source_id":target["source_id"],
                                       "database_id":target["database_id"]},
               "unverified synthetic page ancestry before property read")
    return hp.uuid_text(raw.get("id"))


def read_normalized_page(transport,raw,target,source,*,require_empty_children=True,extra_hosts=None):
    hp.require(type(transport) is FixtureTransport,"only synthetic fixture transport accepted")
    opts=options_from_source(target,source)
    pid=checked_page_id(raw,target)
    props={}
    for logical,typ in target["schema"].items():
        if typ in {"title","rich_text"}:
            propid=target["properties"][logical]
            props[propid]=_read_all(lambda params,p=propid:transport.request(
                "GET",f"/pages/{pid}/properties/{p}",params=params))
    children=_read_all(lambda params:transport.request("GET",f"/blocks/{pid}/children",params=params))
    return normalize_page(raw,target,opts,expected_page_id=pid,property_pages=props,
                          children_pages=children,require_complete_properties=True,
                          require_empty_children=require_empty_children,extra_hosts=hp.reviewed_extra_hosts(extra_hosts))


class OfficialFixtureAdapter:
    """Coherent normalized synthetic adapter used by the existing seed protocol."""
    def __init__(self,plan,transport,ledger,authority,*,now,event_fault=None):
        hp.require(type(transport) is FixtureTransport and type(ledger) is DurableLedger
                   and type(authority) is LocalSeedAuthority and authority.local_simulation_only is True
                   and authority.owner_scope_attested is True and authority.plan_digest==plan["plan_digest"]
                   and transport.plan_digest==plan["plan_digest"]
                   and authority.expected_revision==plan["expected_revision"]
                   and hp.is_sha(authority.boundary_digest),"exact local synthetic authority required")
        hp.require(ledger.private and ledger.durable and ledger.exclusive,"open local ledger required")
        validate_plan(plan)
        self.plan=deepcopy(plan);self.transport=transport;self.ledger=ledger;self.authority=authority
        hp.require(type(authority.extra_hosts) is tuple,"synthetic host authority must be immutable")
        self.extra_hosts=hp.reviewed_extra_hosts(dict(authority.extra_hosts))
        hp.require(authority.extra_hosts==tuple(sorted(self.extra_hosts.items()))
                   and (authority.extra_hosts_digest==hp.digest(self.extra_hosts)
                        or (not self.extra_hosts and authority.extra_hosts_digest is None)),
                   "reviewed synthetic host authority differs")
        self.now=now;self.targets=deepcopy(plan["targets"]);self.revision=plan["expected_revision"]
        self.head_verified=self.source_verified=self.identities_verified=self.complete_archive_all=True
        b=transport.boundary
        checked_targets,_,boundary_revision=hp.target_properties(b,now,must_empty=False)
        hp.require(checked_targets==self.targets and hp.digest(boundary_revision)==authority.boundary_digest,
                   "approved synthetic boundary evidence differs")
        # The original empty-draft witness remains valid for a restart. A
        # refreshed nonempty boundary must describe exactly the known
        # receipt-backed inventory; the independent snapshot below the
        # protocol preflight still verifies current membership and content.
        boundary_ids={(t.name,pid) for t in b.targets for pid in hp.verified_pages(
            t.pages,t.source_id,hp.MAX_PROJECTS if t.name=="Projects" else hp.MAX_PUBLICATIONS,must_empty=False)}
        if boundary_ids:
            receipt_ids={(r.intent.catalog,r.page_id) for r in ledger.receipts.values()}
            hp.require(boundary_ids==receipt_ids,"refreshed boundary inventory differs from receipts")
        # Validate every proposed public URL against the independently reviewed
        # authority before any create, including a never-before-observed release.
        sources={t.name:t.source for t in b.targets}
        for row in self.plan["rows"]:
            name=row["catalog"];t=self.targets[name];opts=options_from_source(t,sources[name])
            raw={"object":"page","id":str(UUID(int=1)),"is_archived":False,"in_trash":False,
                 "public_url":None,"parent":{"type":"data_source_id","data_source_id":t["source_id"],
                                              "database_id":t["database_id"]},
                 "properties":page_properties(t,opts,row["properties"])}
            normalize_page(raw,t,opts,extra_hosts=self.extra_hosts)
        self.private=b.private_sharing_attested;self.draft=b.landing["public_url"] is None
        self.sole_writer=b.sole_writer_attested;self.landing_public_url=b.landing["public_url"]
        self.unused_history_verified=b.new_draft_attested
        self._pending_page=None
        hp.require(event_fault is None or type(event_fault) is Fault and
                   event_fault.stage in {"after_intent","after_receipt"} and event_fault.action=="interrupt",
                   "unsupported synthetic adapter interruption")
        self._event_fault=event_fault;self._fault_used=False
        self._rows={(r["catalog"],r["key"]):r for r in plan["rows"]}

    @property
    def create_calls(self):return self.transport.create_calls

    def event(self,stage,ordinal):
        f=self._event_fault
        if f and not self._fault_used and f.stage==stage and f.ordinal==ordinal:
            self._fault_used=True;raise SimulatedInterruption("synthetic adapter interrupted")

    def _normalize(self,raw,name,source,*,expected=None):
        t=self.targets[name]
        norm=read_normalized_page(self.transport,raw,t,source,extra_hosts=self.extra_hosts)
        pid=norm.page_id
        if expected is not None:
            assert_matches(norm,expected,require_private=True,require_empty_children=True,
                           require_complete_properties=True)
            # Only after semantic verification, adapt exact reviewed payload
            # order/shape to legacy in-memory exact_page proof boundary.
            actual=deepcopy(expected)
        else:
            actual=norm.properties
        return FakePage(pid,t["database_id"],t["source_id"],actual,norm.public_url,
                        norm.archived,norm.in_trash)

    def _verified_existing_row(self,pid,receipts_by_page):
        known=receipts_by_page.get(pid)
        if known:return self._rows[(known.intent.catalog,known.intent.key)]["properties"]
        if self._pending_page is not None and self._pending_page[0]==pid:
            return self._pending_page[1]
        return None   # no URL/title adoption; caller detects unknown ID

    def snapshot(self):
        hp.require(self.transport.plan_digest==self.plan["plan_digest"]
                   and self.transport.revision==self.revision and self.transport.targets==self.targets,
                   "synthetic plan/source/target revision drift")
        b=self.transport.boundary
        landing=self.transport.request("GET",f"/pages/{b.landing_id}")
        hp.active_landing(landing,b.landing_id)
        children=_read_all(lambda params:self.transport.request("GET",f"/blocks/{b.landing_id}/children",params=params),
                           expected_type="block")
        blocks=tuple(block for p in children for block in p.response["results"])
        target_reads=[];out=[];raw_catalogs=[]
        # One verified ledger snapshot per aggregate read, under its sole
        # writer context. No O(n) extra durable chain reads per row.
        receipts=self.ledger.receipts
        receipts_by_page={r.page_id:r for r in receipts.values()}
        hp.require(len(receipts_by_page)==len(receipts),"duplicate owned fixture receipt ID")
        allowed={pid:r.intent.catalog for pid,r in receipts_by_page.items()}
        if self._pending_page is not None:
            pid,_,catalog=self._pending_page
            hp.require(pid not in allowed or allowed[pid]==catalog,"pending receipt ancestry differs")
            allowed[pid]=catalog
        seen=set()
        for name,t in self.targets.items():
            db=self.transport.request("GET",f"/databases/{t['database_id']}")
            src=self.transport.request("GET",f"/data_sources/{t['source_id']}")
            pages=_read_all(lambda params:self.transport.request("POST",f"/data_sources/{t['source_id']}/query",
                             body={**params,"archive_status":"all"}),page_size=26 if name=="Projects" else 100,
                             expected_type="page_or_data_source")
            # Complete both scoped query inventories and verify known identities
            # before any row property or child read.
            for pg in pages:
                for raw in pg.response["results"]:
                    pid=checked_page_id(raw,t)
                    hp.require(pid not in seen and allowed.get(pid)==name,"unapproved synthetic inventory ID")
                    seen.add(pid)
            raw_catalogs.append((name,t,db,src,pages))
        hp.require(seen==set(allowed),"synthetic inventory differs from receipts/acknowledgment")
        for name,t,db,src,pages in raw_catalogs:
            normalized_queries=[]
            for p in pages:
                r=deepcopy(p.response);normalized=[]
                for raw in r["results"]:
                    page=self._normalize(raw,name,src,expected=self._verified_existing_row(raw["id"],receipts_by_page))
                    out.append(page)
                    normalized.append({"object":"page","id":page.page_id,"in_trash":page.in_trash,
                                       "public_url":page.public_url,
                                       "parent":{"type":"data_source_id","data_source_id":page.source_id}})
                r["results"]=normalized
                normalized_queries.append(hp.QueryPage(p.cursor,"all",r))
            target_reads.append(hp.TargetRead(name,t["database_id"],t["source_id"],db,src,tuple(normalized_queries)))
        observed=replace(b,landing=landing,children=blocks,targets=tuple(target_reads),complete_children=True)
        targets,_,boundary_revision=hp.target_properties(observed,self.now,must_empty=False)
        hp.require(targets==self.targets and hp.digest(boundary_revision)==self.authority.boundary_digest,
                   "synthetic target schema/root boundary drift")
        return out

    def create_page(self,catalog,properties,ordinal,*,revision,target,expected_ids):
        hp.require(self.authority.owner_scope_attested is True and revision==self.authority.expected_revision
                   and self.authority.plan_digest==self.plan["plan_digest"],"synthetic authority changed")
        row=self.plan["rows"][ordinal-1]
        hp.require(row["catalog"]==catalog and row["properties"]==properties and target==self.targets[catalog]
                   and self.ledger.pending==row_intent(self.plan,row),
                   "exact durable pending intent required before synthetic create")
        pages=self.snapshot()
        hp.require({p.page_id for p in pages}==expected_ids and len(pages)==len(expected_ids),
                   "synthetic target inventory changed")
        permit=LocalCreatePermit(catalog,deepcopy(properties),target["source_id"],self.plan["plan_digest"],
                                  revision,frozenset(expected_ids),ordinal)
        raw=self.transport.request("POST","/pages",body={"parent":{"data_source_id":target["source_id"]},
                                   "properties":deepcopy(properties)},permit=permit)
        hp.require(isinstance(raw,dict) and raw.get("object")=="page","uncertain synthetic create acknowledgment")
        pid=hp.uuid_text(raw.get("id"))
        hp.require(pid not in expected_ids and raw.get("parent",{}).get("data_source_id")==target["source_id"]
                   and raw.get("parent",{}).get("database_id")==target["database_id"],
                   "uncertain synthetic create ancestry")
        self._pending_page=(pid,deepcopy(properties),catalog)
        return {"id":pid}

    def read_page(self,page_id,ordinal):
        hp.require(self._pending_page is not None and self._pending_page[0]==page_id,
                   "readback not bound to acknowledged pending page")
        _,expected,catalog=self._pending_page
        self.snapshot()  # complete both inventories before separate acknowledged readback
        t=self.targets[catalog]
        src=self.transport.request("GET",f"/data_sources/{t['source_id']}")
        raw=self.transport.request("GET",f"/pages/{page_id}")
        hp.require(checked_page_id(raw,t)==page_id,"unexpected acknowledged readback identity")
        return self._normalize(raw,catalog,src,expected=expected)


def simulate_official_seed(plan,transport,ledger,authority,*,now,execute=False,event_fault=None):
    hp.require(type(transport) is FixtureTransport and type(ledger) is DurableLedger
               and type(execute) is bool,"exact synthetic transport and durable ledger required")
    adapter=OfficialFixtureAdapter(plan,transport,ledger,authority,now=now,event_fault=event_fault)
    result=_simulate_checked(plan,adapter,ledger,execute=execute)
    return {**result,"transport":"OFFICIAL_SHAPE_FIXTURE_ONLY","live_notion_writes":0}
