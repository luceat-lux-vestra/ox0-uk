"""Read-only integration with the existing protected Notion REST client.

No entry point, credential acquisition, network transport construction, write
route, scheduling or publication. The deployment boundary must supply the
already-authorized client and independently verified run/scope evidence; the
evidence fields below are not themselves an authentication or ACL mechanism.
The existing protected environment workflow remains the only intended lane.
"""
from copy import deepcopy
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from urllib.parse import quote, unquote, urlencode
from typing import Callable, Protocol
import re
import time

import hub_projection as h
from notion_response import PropertyPage, normalize_page, options_from_source, validate_target, assert_matches
from fake_seed_protocol import validate_plan, row_intent
from durable_ledger import DurableLedger

REPOSITORY = "luceat-lux-vestra/ox0-uk"
OWNER_ID = "7198776"
ENVIRONMENT = "notion-catalog-read"
VERSION = "2026-12-01"
RUN_SHA = re.compile(r"[a-f0-9]{40}")
MAX_REQUESTS = 500
MAX_SECONDS = 240

@dataclass(frozen=True)
class ReadBudget:
    projects: int
    publications: int
    minimum_requests: int
    reserved_requests: int
    request_headroom: int

def plan_read_budget(projects, publications):
    """Admit one complete, bounded readback, not the full projection limit.

    Reserve the maximum cursor-chain budget for the landing children and
    both archive-all queries, plus the direct landing/database/source reads.
    Per owned row the floor is Page GET, one list request per textual
    property, and one empty-child list. Additional dependent pagination,
    real latency, or throttling can still fail closed under the unchanged
    runtime request/deadline guards; this is not a throughput guarantee.
    """
    h.require(type(projects) is int and 0<=projects<=h.MAX_PROJECTS
              and type(publications) is int and 0<=publications<=h.MAX_PUBLICATIONS,
              "invalid catalog read sizes")
    # One landing GET, and database + source GET for each catalog.
    direct=1+2*2
    # Three complete lists: root children plus two catalog queries.
    minimum_collections=1+max(1,(projects+25)//26)+max(1,(publications+99)//100)
    reserved_collections=3*h.MAX_QUERY_PAGES
    floor=lambda schema:2+sum(t in {"title","rich_text"} for t in schema.values())
    owned=projects*floor(h.PROJECT_SCHEMA)+publications*floor(h.PUBLICATION_SCHEMA)
    minimum=direct+minimum_collections+owned
    reserved=direct+reserved_collections+owned
    h.require(reserved<=MAX_REQUESTS,
              "single-pass read capacity exceeded; reviewed resumable reconciliation required")
    return ReadBudget(projects,publications,minimum,reserved,MAX_REQUESTS-reserved)


class ExistingReadClient(Protocol):
    """The existing #5 authorized fixed-origin REST client's call contract."""
    def __call__(self, method: str, path: str, body: dict | None = None) -> dict: ...

@dataclass(frozen=True)
class ReviewedScope:
    targets: dict
    root_blocks: tuple
    option_digest: str
    extra_hosts: dict
    # Exact reviewed receipt-derived known page payloads, no manual adoption.
    owned_rows: dict
    draft_only: bool
    ledger_plan_digest: str | None
    ledger_state_digest: str | None
    digest: str

@dataclass(frozen=True)
class ReviewedRun:
    repository: str
    owner_id: str
    actor_id: str
    event: str
    ref: str
    head: str
    workflow_sha: str
    verified_current_main: str
    protected_ref: bool
    environment: str
    environment_approval_verified: bool
    run_attempt: int
    api_version: str
    scope_digest: str

@dataclass(frozen=True)
class ReadObservation:
    captured_at: datetime
    scope_digest: str
    root_visibility_observed: str | None
    database_visibility_observed: dict
    options_digest: str
    root_blocks_digest: str
    normalized_pages: tuple
    normalized_digest: str
    requests: int
    # This is API-visible metadata, never an assertion of private sharing,
    # sole writer, unused Trash history, publication or write readiness.
    sharing_verified: bool = False
    writes: int = 0


def root_block_digest(block):
    """Hash only stable, reviewed target-root block contents, not metadata."""
    h.require(isinstance(block, dict) and block.get("object") == "block"
              and block.get("in_trash") is False, "unverified landing block")
    ident = h.uuid_text(block.get("id"))
    typ = block.get("type")
    h.require(typ in {"child_database","heading_1","heading_2","heading_3","paragraph","divider"},
              "unreviewed landing block type")
    if typ != "child_database":
        h.require(block.get("has_children") is False, "unreviewed nested landing content")
    h.require(isinstance(block.get(typ), dict), "missing landing block content")
    # Exact stable content including link/annotation data; approval is over
    # this digest, not just the identity. Never print or export the block.
    return h.digest({"id":ident,"type":typ,"contents":block[typ]})


def _scope_digest(scope):
    return h.digest({"targets":scope.targets,"root_blocks":scope.root_blocks,
                     "options":scope.option_digest,"release_hosts":scope.extra_hosts,
                     "owned_rows":scope.owned_rows,
                     "draft_only":scope.draft_only,"ledger_plan":scope.ledger_plan_digest,
                     "ledger_state":scope.ledger_state_digest})


def _validated_scope(scope):
    h.require(type(scope) is ReviewedScope and type(scope.draft_only) is bool
              and h.is_sha(scope.option_digest) and h.is_sha(scope.digest)
              and isinstance(scope.targets,dict) and set(scope.targets)=={"Projects","Publications"}
              and isinstance(scope.owned_rows,dict) and set(scope.owned_rows)==set(scope.targets)
              and isinstance(scope.root_blocks,tuple) and 2<=len(scope.root_blocks)<=h.MAX_ROOT_CHILDREN
              and isinstance(scope.extra_hosts,dict) and h.reviewed_extra_hosts(scope.extra_hosts)==scope.extra_hosts,
              "invalid reviewed scope")
    h.require(all(isinstance(item,tuple) and len(item)==2 and h.uuid_text(item[0]) and h.is_sha(item[1])
                  for item in scope.root_blocks),"invalid ordered root block evidence")
    root_ids={x for x,_ in scope.root_blocks}
    h.require(len(root_ids)==len(scope.root_blocks),"duplicate reviewed root block")
    h.require((scope.ledger_plan_digest is None and scope.ledger_state_digest is None)
              or (h.is_sha(scope.ledger_plan_digest) and h.is_sha(scope.ledger_state_digest)),
              "invalid receipt lineage proof")
    h.require(scope.ledger_plan_digest is not None or all(not rows for rows in scope.owned_rows.values()),
              "owned rows require a verified ledger lineage")
    ids=[]; roots=set()
    for name,target in scope.targets.items():
        schema,properties=validate_target(target)
        decoded=[unquote(_property_segment(properties[k]),errors="strict") for k,v in schema.items()
                 if v in {"title","rich_text"}]
        h.require(len(decoded)==len(set(decoded)),"ambiguous decoded text property identity")
        h.require(schema==(h.PROJECT_SCHEMA if name=="Projects" else h.PUBLICATION_SCHEMA),
                  "unexpected catalog purpose")
        ids.extend((target["database_id"],target["source_id"]));roots.add(target["landing_id"])
        rows=scope.owned_rows[name]
        h.require(isinstance(rows,dict) and len(rows)<=(h.MAX_PROJECTS if name=="Projects" else h.MAX_PUBLICATIONS),
                  "invalid reviewed row inventory")
        for pid,properties in rows.items():
            ids.append(h.uuid_text(pid))
            h.require(isinstance(properties,dict) and set(properties)==set(target["properties"].values()),
                      "unreviewed row property scope")
    # Use the same admission contract for all actual scopes, including
    # manually malformed or stale scope inputs, before any transport use.
    plan_read_budget(len(scope.owned_rows["Projects"]),len(scope.owned_rows["Publications"]))
    h.require(len(roots)==1 and len(set(ids)|roots)==1+len(ids)
              and {v["database_id"] for v in scope.targets.values()}<=root_ids
              and root_ids.intersection(set(ids)|roots)=={v["database_id"] for v in scope.targets.values()}
              and scope.digest==_scope_digest(scope), "ambiguous or changed reviewed scope")


def reviewed_scope(targets, root_blocks, option_digest, *, prior_plan=None, ledger=None,
                   draft_only=True, extra_hosts=None):
    """Build a private read scope from reviewed identities and owned receipts.

    Initial empty-draft inspection requires no prior ledger. Recovery of known
    rows demands the exact original plan and open verified durable ledger.
    Unknown pending intent stops before any API read; no URL/title adoption.
    Root block evidence is an ordered tuple of (ID, digest) pairs captured
    across all pages. Release hosts are separately owner-reviewed input.
    """
    rows={"Projects":{},"Publications":{}}
    plan_digest=state_digest=None
    if prior_plan is not None or ledger is not None:
        validate_plan(prior_plan)
        # The complete intended plan must also be recoverable within this
        # single-pass lane, even while only a subset has durable receipts.
        planned_counts={name:sum(row["catalog"]==name for row in prior_plan["rows"])
                        for name in ("Projects","Publications")}
        plan_read_budget(planned_counts["Projects"],planned_counts["Publications"])
        h.require(prior_plan["targets"]==targets and type(ledger) is DurableLedger
                  and ledger.private and ledger.durable and ledger.exclusive,
                  "exact durable receipt inventory required")
        state=ledger._snapshot()
        plan_digest=prior_plan["plan_digest"]
        h.require(state.pending is None and
                  ((state.tail_seq==0 and state.binding is None and state.revision is None and not state.receipts)
                   or (state.tail_seq>0 and state.binding==plan_digest and
                       state.revision==prior_plan["expected_revision"] and bool(state.receipts))),
                  "pending or mismatched receipt lineage")
        state_digest=h.digest({"id":state.ledger_id,"tail":state.tail_seq,"hash":state.tail_hash,
                               "binding":state.binding,"revision":state.revision})
        planned={(r["catalog"],r["key"]):r for r in prior_plan["rows"]}
        for key,rec in state.receipts.items():
            h.require(key in planned and rec.intent==row_intent(prior_plan,planned[key]),
                      "receipt does not match exact reviewed plan")
            rows[rec.intent.catalog][h.uuid_text(rec.page_id)]=deepcopy(planned[key]["properties"])
    provisional=ReviewedScope(deepcopy(targets),deepcopy(root_blocks),option_digest,
                              h.reviewed_extra_hosts(extra_hosts),rows,draft_only,
                              plan_digest,state_digest,"")
    scope=ReviewedScope(**{**vars(provisional),"digest":_scope_digest(provisional)})
    _validated_scope(scope)
    return scope


def _require_run(run, scope):
    h.require(type(run) is ReviewedRun and run.repository==REPOSITORY
              and run.owner_id==OWNER_ID and run.actor_id==OWNER_ID
              and run.event=="workflow_dispatch" and run.ref=="refs/heads/main"
              and isinstance(run.head,str) and RUN_SHA.fullmatch(run.head)
              and run.head==run.workflow_sha==run.verified_current_main
              and run.protected_ref is True and run.environment==ENVIRONMENT
              and run.environment_approval_verified is True and type(run.run_attempt) is int
              and run.run_attempt==1 and run.api_version==VERSION and run.scope_digest==scope.digest,
              "normal protected read environment approval required")


def _visibility(value):
    # Reuse the official pure shape validator, not any ACL inference.
    from notion_response import _public_url
    return _public_url(value)


def _property_segment(value):
    # Notion returns opaque, URL-encoded property identifiers. A documented
    # identifier contains canonical escaped backslashes inside the ID; preserve
    # those escapes as one reviewed URI segment, never raw path separators.
    # https://developers.notion.com/reference/property-object
    h.require(isinstance(value,str) and h.TOKEN.fullmatch(value) and
              not re.search(r"%(?![0-9A-Fa-f]{2})",value), "invalid property path identity")
    try:
        decoded=unquote(value,errors="strict")
    except UnicodeError:
        raise h.Blocked("invalid property path identity") from None
    h.require(decoded not in {".",".."} and not any(x in decoded for x in ("/","?","#","%"))
              and all(ord(x)>=32 and ord(x)!=127 for x in decoded), "ambiguous property path identity")
    if "\\" in decoded:
        # Only the canonical, already-encoded opaque form is supported.
        # No leading/trailing separator or dot segment, even after decoding.
        h.require(value==quote(decoded,safe="") and not decoded.startswith("\\")
                  and not decoded.endswith("\\")
                  and not any(part in {".",".."} for part in decoded.split("\\")),
                  "ambiguous property path identity")
    return quote(value,safe="%")


class _ScopedReader:
    """Only fixed path templates are generated from exact reviewed IDs."""
    def __init__(self, read,scope,monotonic,check_lineage):
        self._read=read
        self._scope=scope
        self._start=monotonic()
        self._clock=monotonic
        self._check_lineage=check_lineage
        self.count=0

    def _call(self,method,path,body=None):
        # Only internal methods build routes; there is no exposed generic
        # action/request method or caller-provided origin/absolute URL.
        h.require(self.count<MAX_REQUESTS and 0<=self._clock()-self._start<=MAX_SECONDS,
                  "bounded read budget exhausted")
        self._check_lineage()
        self.count+=1
        try:
            obj=self._read(method,path,body)
        except Exception:
            # Existing client handles fixed HTTPS origin, no redirect, its
            # timeout and response-size cap. No transport retry or raw errors.
            raise h.Blocked("protected read request failed") from None
        h.require(0<=self._clock()-self._start<=MAX_SECONDS and isinstance(obj,dict),
                  "read deadline or response shape exceeded")
        self._check_lineage()
        return obj

    def require_deadline(self):
        h.require(0<=self._clock()-self._start<=MAX_SECONDS,
                  "read deadline exceeded")

    def root(self,landing):
        return self._call("GET","/pages/"+landing)
    def database(self,target):
        return self._call("GET","/databases/"+target["database_id"])
    def source(self,target):
        return self._call("GET","/data_sources/"+target["source_id"])

    def lists(self,path,typ,*,limit=100,bound=100,query=False):
        cursor=None;seen=set();pages=[];total=0
        for _ in range(h.MAX_QUERY_PAGES):
            h.require(cursor not in seen,"cyclic reader pagination")
            seen.add(cursor)
            params={"page_size":limit}
            if cursor is not None:params["start_cursor"]=cursor
            if query:
                obj=self._call("POST",path,{**params,"archive_status":"all"})
            else:
                obj=self._call("GET",path+"?"+urlencode(params))
            h.require(obj.get("object")=="list" and obj.get("type")==typ
                      and isinstance(obj.get(typ),dict) and type(obj.get("has_more")) is bool
                      and isinstance(obj.get("results"),list) and len(obj["results"])<=limit
                      and "next_cursor" in obj,"incomplete protected read pagination")
            total+=len(obj["results"])
            h.require(total<=bound,"protected inventory exceeds scope bound")
            if "request_status" in obj:
                status=obj["request_status"]
                h.require(isinstance(status,dict) and status.get("type")=="complete"
                          and status.get("incomplete_reason") is None,"incomplete protected read result")
            pages.append(PropertyPage(cursor,obj))
            cursor=obj["next_cursor"]
            if not obj["has_more"]:
                h.require(cursor is None,"wrong cursor termination")
                return tuple(pages)
            h.require(isinstance(cursor,str) and 0<len(cursor)<=512
                      and all(ord(x)>=32 and ord(x)!=127 for x in cursor),"missing or invalid protected read cursor")
        raise h.Blocked("protected read pagination over bound")

    def root_children(self,landing):
        return self.lists("/blocks/"+landing+"/children","block",bound=h.MAX_ROOT_CHILDREN)
    @staticmethod
    def _filters(target):
        # 2026-12-01 query defaults to title-only. The official REST API
        # accepts repeated property names or IDs. Exact logical names are
        # validated against reviewed schema and source property IDs; using
        # names avoids double-encoding already URL-escaped provider IDs.
        schema,_=validate_target(target)
        return "?"+urlencode([("filter_properties",name) for name in sorted(schema)])

    def query(self,target,name):
        # Query is the Notion read-only POST operation. No write endpoint.
        return self.lists("/data_sources/"+target["source_id"]+"/query"+self._filters(target),"page_or_data_source",
                          limit=26 if name=="Projects" else 100,
                          bound=h.MAX_PROJECTS if name=="Projects" else h.MAX_PUBLICATIONS,query=True)
    def normalize_owned(self,raw,target,options,expected):
        pid=h.uuid_text(raw.get("id"))
        # All IDs and ancestry were verified before this dependent-read path.
        observed=self._call("GET","/pages/"+pid+self._filters(target))
        h.require(observed.get("object")=="page" and observed.get("id")==pid
                  and observed.get("parent")=={"type":"data_source_id","data_source_id":target["source_id"],
                                                "database_id":target["database_id"]},
                  "known page readback ancestry changed")
        h.require(observed.get("is_archived") is False and observed.get("in_trash") is False
                  and "public_url" in observed and
                  _visibility(observed["public_url"])==_visibility(raw["public_url"])
                  and (not self._scope.draft_only or observed["public_url"] is None),
                  "known page readback visibility or archive changed")
        props={}
        for name,typ in target["schema"].items():
            if typ in {"title","rich_text"}:
                propid=target["properties"][name]
                props[propid]=self.lists("/pages/"+pid+"/properties/"+_property_segment(propid),
                                         "property_item")
        children=self.lists("/blocks/"+pid+"/children","block",bound=0)
        norm=normalize_page(observed,target,options,expected_page_id=pid,property_pages=props,
                            children_pages=children,require_empty_children=True,require_complete_properties=True,
                            extra_hosts=self._scope.extra_hosts)
        query_norm=normalize_page(raw,target,options,expected_page_id=pid,property_pages=props,
                            children_pages=children,require_empty_children=True,require_complete_properties=True,
                            extra_hosts=self._scope.extra_hosts)
        h.require(norm==query_norm,"query and independent page readback differ")
        assert_matches(norm,expected,require_private=self._scope.draft_only)
        return norm


def inspect_scoped(read: ExistingReadClient,scope: ReviewedScope,run: ReviewedRun,*,enabled=False,
                   prior_plan=None,ledger=None,now: Callable[[],datetime]=lambda:datetime.now(timezone.utc),
                   monotonic: Callable[[],float]=time.monotonic):
    """Actual protected-client contract, inert unless explicitly enabled.

    The caller must enforce the *real* normal environment approval, secret
    boundary, latest-head check and owner authorization, not fabricate run
    metadata. No standalone caller or production activation is shipped.
    Return values are private memory only: callers may report aggregate counts
    but must never log raw response, IDs, payload, digest-to-private-content
    mapping or authorization material.
    """
    h.require(type(enabled) is bool,"invalid inspection switch")
    if not enabled:
        return None
    try:
        # Snapshot mutable data before checking, to avoid caller-side drift.
        h.require(type(scope) is ReviewedScope,"exact reviewed read scope required")
        s=deepcopy(scope);_validated_scope(s);_require_run(run,s)
        if s.ledger_plan_digest is None:
            h.require(prior_plan is None and ledger is None,"unexpected receipt lineage input")
            def check_lineage():pass
        else:
            # Reconstruct the exact reviewed scope from the *active* durable
            # ledger before any request, and bind to the verified state head.
            # A stale previously assembled scope cannot survive a new pending
            # intent, receipt, or a different ledger/plan.
            rebuilt=reviewed_scope(s.targets,s.root_blocks,s.option_digest,
                                   prior_plan=prior_plan,ledger=ledger,draft_only=s.draft_only,extra_hosts=s.extra_hosts)
            h.require(rebuilt==s,"reviewed receipt scope changed")
            def check_lineage():
                state=ledger._snapshot()
                h.require(state.pending is None and
                          h.digest({"id":state.ledger_id,"tail":state.tail_seq,"hash":state.tail_hash,
                                    "binding":state.binding,"revision":state.revision})==s.ledger_state_digest,
                          "reviewed receipt lineage changed")
        started=now();h.fresh(started,started)
        reader=_ScopedReader(read,s,monotonic,check_lineage)
        landing=next(iter(s.targets.values()))["landing_id"]
        root=reader.root(landing)
        h.require(root.get("object")=="page" and root.get("id")==landing
                  and root.get("parent")=={"type":"workspace","workspace":True}
                  and root.get("in_trash") is False and "public_url" in root,
                  "unverified landing identity")
        root_vis=_visibility(root["public_url"])
        h.require(not s.draft_only or root_vis is None,"unexpected published draft")
        block_by_id=dict(s.root_blocks); observed_blocks=[]; block_ids=set()
        db_ids=set()
        for pg in reader.root_children(landing):
            for block in pg.response["results"]:
                ident=h.uuid_text(block.get("id"))
                h.require(ident in block_by_id and ident not in block_ids,
                          "unexpected or duplicate root block")
                content=root_block_digest(block);block_ids.add(ident)
                h.require(content==block_by_id[ident],"unreviewed root block content")
                observed_blocks.append((ident,content))
                if block.get("type")=="child_database":db_ids.add(ident)
        h.require(tuple(observed_blocks)==s.root_blocks and db_ids=={t["database_id"] for t in s.targets.values()},
                  "root scope changed")
        options={};db_vis={};inventories={}
        # Acquire and validate BOTH complete target inventories before any
        # dependent per-page properties or children reads.
        seen=set()
        reserved={landing,*block_by_id,*[t["source_id"] for t in s.targets.values()]}
        for name,t in s.targets.items():
            db=reader.database(t)
            h.require(db.get("object")=="database" and db.get("id")==t["database_id"]
                      and db.get("parent")=={"type":"page_id","page_id":landing}
                      and db.get("in_trash") is False and "public_url" in db
                      and isinstance(db.get("data_sources"),list)
                      and [x.get("id") for x in db["data_sources"]]==[t["source_id"]],
                      "unverified catalog ancestry")
            db_vis[name]=_visibility(db["public_url"])
            h.require(not s.draft_only or db_vis[name] is None,"unexpected published draft catalog")
            options[name]=options_from_source(t,reader.source(t))
            rows={}
            for pg in reader.query(t,name):
                for raw in pg.response["results"]:
                    h.require(isinstance(raw,dict) and raw.get("object")=="page"
                              and raw.get("parent")=={"type":"data_source_id","data_source_id":t["source_id"],
                                                      "database_id":t["database_id"]},
                              "unverified row ancestry")
                    pid=h.uuid_text(raw.get("id"))
                    h.require(pid in s.owned_rows[name] and pid not in seen and pid not in reserved
                              and raw.get("is_archived") is False and raw.get("in_trash") is False
                              and "public_url" in raw,"unknown, archived or duplicate row")
                    vis=_visibility(raw["public_url"])
                    h.require(not s.draft_only or vis is None,"unexpected published draft row")
                    seen.add(pid);rows[pid]=raw
            h.require(set(rows)==set(s.owned_rows[name]),"known row missing; operator review required")
            inventories[name]=rows
        h.require(h.digest(options)==s.option_digest,"approved option metadata changed")
        normalized=[]
        for name,t in s.targets.items():
            for pid,raw in sorted(inventories[name].items()):
                normalized.append(reader.normalize_owned(raw,t,options[name],s.owned_rows[name][pid]))
        check_lineage()
        ended=now();h.fresh(started,ended)
        nd=h.digest([asdict(p) for p in sorted(normalized,key=lambda p:p.page_id)])
        observation=ReadObservation(started,s.digest,root_vis,db_vis,s.option_digest,
                                    h.digest(observed_blocks),tuple(sorted(normalized,key=lambda p:p.page_id)),nd,reader.count)
        reader.require_deadline()
        return observation
    except h.Blocked:
        raise
    except (TypeError,ValueError,KeyError,AttributeError,OverflowError):
        raise h.Blocked("protected read input or response malformed") from None
