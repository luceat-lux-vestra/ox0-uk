"""Read-only official-shaped synthetic inventory -> current reconciliation plan.
No actual API/acquisition client, write/update/delete/publish, scheduler or
persistent run claim. Factories are for deterministic synthetic fixtures.
"""
from copy import deepcopy
from dataclasses import asdict,dataclass,replace
from datetime import datetime,timedelta
import hub_projection as hp
from official_fixture_adapter import FixtureTransport,_read_all,read_normalized_page,checked_page_id
from notion_response import options_from_source
from scheduled_reconcile import CurrentTarget
from fake_seed_protocol import validate_plan
from urllib.parse import urlsplit

@dataclass(frozen=True)
class CurrentInventory:
    captured_at:datetime
    targets:dict
    options:dict
    option_digest:str
    metadata_digest:str
    boundary_metadata_digest:str
    pages:tuple
    sharing_state:str
    approved_sharing_state:str
    owner_sharing_verified:bool
    public_safe_attested:bool
    sole_writer:bool
    option_metadata_unchanged_verified:bool
    extra_hosts:tuple=()
    acquisition_digest:str=""


def inventory_digest(inv):
    """Recompute all normalized values used by reconciliation from observation.
    The boundary hash is from the verified read of exact root/child/catalog
    metadata; raw text never leaves fixture acquisition.
    """
    hp.require(type(inv) is CurrentInventory and hp.is_sha(inv.boundary_metadata_digest)
               and hp.digest(inv.options)==inv.option_digest,
               "current inventory option or boundary evidence malformed")
    hp.require(len({p.page_id for p in inv.pages})==len(inv.pages),
               "duplicate normalized observation IDs")
    host_mapping=hp.reviewed_extra_hosts(dict(inv.extra_hosts))
    hp.require(inv.extra_hosts==tuple(sorted(host_mapping.items())),"invalid reviewed current host authority")
    return hp.digest({"extra_hosts":host_mapping,"boundary":inv.boundary_metadata_digest,
                      "targets":inv.targets,"options":inv.option_digest,
                      "sharing":inv.sharing_state,"approved_sharing":inv.approved_sharing_state,
                      "owner_sharing_verified":inv.owner_sharing_verified,
                      "public_safe":inv.public_safe_attested,"sole_writer":inv.sole_writer,
                      "option_continuity":inv.option_metadata_unchanged_verified,
                      "pages":[asdict(p) for p in sorted(inv.pages,key=lambda p:p.page_id)]})


def inventory_acquisition_digest(inv):
    """Bind the acquisition time to content without changing content matching.

    This is a consistency witness for the synthetic observation, not an
    authentication signature or substitute for independent acquisition.
    """
    hp.require(type(inv) is CurrentInventory and hp.is_sha(inv.metadata_digest)
               and isinstance(inv.captured_at,datetime) and inv.captured_at.utcoffset()==timedelta(0),
               "invalid current acquisition witness input")
    return hp.digest({"inventory":inv.metadata_digest,"captured_at":inv.captured_at.isoformat()})


def approved_options_digest(plan,boundary):
    """Private separately reviewed seed options continuity anchor."""
    validate_plan(plan)
    sources={t.name:t.source for t in boundary.targets}
    hp.require(set(sources)==set(plan["targets"]),"missing reviewed schema targets")
    return hp.digest({k:options_from_source(t,sources[k]) for k,t in plan["targets"].items()})


def visibility_url(value):
    if value is None:
        return
    hp.require(isinstance(value,str) and 0<len(value)<=2000
               and not any(c.isspace() or ord(c)<32 or ord(c)==127 for c in value),
               "invalid current public URL observation")
    try:
        p=urlsplit(value)
        hp.require(p.scheme=="https" and bool(p.hostname) and p.netloc==p.hostname
                   and not p.query and not p.fragment and "?" not in value and "#" not in value,
                   "invalid current public URL observation")
    except (ValueError,TypeError):
        raise hp.Blocked("invalid current public URL observation") from None


def read_current_fixture(prior_plan,transport,now,*,expected_option_digest,
                         sharing_state,approved_sharing_state,owner_sharing_verified,
                         approved_root_block_ids,extra_hosts=None,expected_extra_hosts_digest=None):
    """Exact target-only read with official-shaped responses and complete cursors.

    The public/owner sharing and public-safe flags are synthetic authorized
    attestations; no authenticated workspace scan or real ACL assertion.
    """
    validate_plan(prior_plan)
    hosts=hp.reviewed_extra_hosts(extra_hosts)
    hp.require(expected_extra_hosts_digest==hp.digest(hosts)
               or (not hosts and expected_extra_hosts_digest is None),
               "reviewed current host authority differs")
    hp.require(type(transport) is FixtureTransport and transport.targets==prior_plan["targets"],
               "exact scoped synthetic inventory required")
    hp.require(owner_sharing_verified is True and sharing_state==approved_sharing_state
               and sharing_state in {"DRAFT","PUBLISHED"} and hp.is_sha(expected_option_digest),
               "unverified current sharing/options scope")
    b=transport.boundary
    hp.fresh(b.captured_at,now)
    hp.require(b.complete_children is True and b.public_safe_attested is True and b.sole_writer_attested is True,
               "unverified public-safe landing or exclusive writer")
    landing_id=next(iter(prior_plan["targets"].values()))["landing_id"]
    root=transport.request("GET",f"/pages/{landing_id}")
    hp.require(root.get("object")=="page" and root.get("id")==landing_id and
               root.get("parent")=={"type":"workspace","workspace":True}
               and root.get("in_trash") is False and "public_url" in root,
               "unverified current landing identity")
    visibility_url(root["public_url"])
    if sharing_state=="DRAFT":
        hp.require(root["public_url"] is None and b.private_sharing_attested is True,
                   "unexpected public or unverified private landing")
    children=_read_all(lambda p:transport.request("GET",f"/blocks/{landing_id}/children",params=p),expected_type="block")
    blocks=[v for p in children for v in p.response["results"]]
    hp.require(len(blocks)<=hp.MAX_ROOT_CHILDREN,"current landing child bound")
    seen=set();dbs=set()
    for x in blocks:
        i=hp.uuid_text(x.get("id"))
        hp.require(i not in seen and i in approved_root_block_ids and
                   x.get("object")=="block" and x.get("in_trash") is False,"unexpected current landing block")
        seen.add(i)
        if x["type"]=="child_database":dbs.add(i)
        else:hp.require(x["type"] in {"heading_1","heading_2","heading_3","paragraph","divider"}
                         and x.get("has_children") is False,"unexpected nested landing content")
    hp.require(seen==set(approved_root_block_ids)
               and dbs=={t["database_id"] for t in prior_plan["targets"].values()},
               "current root-child boundary differs")
    options={};pages=[];raw_metadata={};raw_catalogs=[];seen_pages=set()
    for name,t in prior_plan["targets"].items():
        db=transport.request("GET",f"/databases/{t['database_id']}")
        src=transport.request("GET",f"/data_sources/{t['source_id']}")
        hp.require(db.get("object")=="database" and db.get("id")==t["database_id"] and
                   db.get("parent")=={"type":"page_id","page_id":landing_id}
                   and db.get("in_trash") is False and "public_url" in db
                   and [x.get("id") for x in db.get("data_sources",[])]==[t["source_id"]],
                   "current target database ancestry unverifiable")
        visibility_url(db["public_url"])
        if sharing_state=="DRAFT":hp.require(db["public_url"] is None,"unexpected public catalog")
        options[name]=options_from_source(t,src)
        raw_metadata[name]=hp.digest({"database":db,"source":src})
        query=_read_all(lambda params:transport.request("POST",f"/data_sources/{t['source_id']}/query",
                             body={**params,"archive_status":"all"}),page_size=26 if name=="Projects" else 100,
                         expected_type="page_or_data_source")
        observed=[raw for q in query for raw in q.response["results"]]
        hp.require(len(observed)<=(hp.MAX_PROJECTS if name=="Projects" else hp.MAX_PUBLICATIONS),
                   "current catalog inventory over bound")
        for raw in observed:
            pid=checked_page_id(raw,t)
            hp.require(pid not in seen_pages,"duplicate current page identity")
            seen_pages.add(pid)
        raw_catalogs.append((t,src,observed))
    option_digest=hp.digest(options)
    hp.require(option_digest==expected_option_digest,"current approved option metadata changed")
    for t,src,observed in raw_catalogs:
        for raw in observed:
            # Read-only observation permits distinct manual/public metadata
            # as a finding; no content body is copied or adopted.
            page=read_normalized_page(transport,raw,t,src,require_empty_children=False,extra_hosts=hosts)
            pages.append(page)
    hp.require(len({x.page_id for x in pages})==len(pages),"duplicate current page identity")
    boundary_digest=hp.digest({"root":root,"approved_children":blocks,"catalogs":raw_metadata})
    inv=CurrentInventory(b.captured_at,deepcopy(prior_plan["targets"]),options,option_digest,
                         "",boundary_digest,tuple(sorted(pages,key=lambda p:p.page_id)),
                         sharing_state,approved_sharing_state,True,b.public_safe_attested,
                         b.sole_writer_attested,True,tuple(sorted(hosts.items())))
    inv=replace(inv,metadata_digest=inventory_digest(inv))
    return replace(inv,acquisition_digest=inventory_acquisition_digest(inv))


@dataclass(frozen=True)
class CurrentProjectionRead:
    acquisition_id:str
    projects:hp.ProjectRead
    publications:tuple
    inventory:CurrentInventory


def _prepare_current(read,registry,now,*,extra_hosts=None):
    inv=read.inventory
    hp.require(type(inv) is CurrentInventory and inv.owner_sharing_verified is True
               and inv.option_metadata_unchanged_verified is True and hp.is_sha(inv.metadata_digest)
               and inventory_digest(inv)==inv.metadata_digest
               and inventory_acquisition_digest(inv)==inv.acquisition_digest,
               "unverified or changed current normalized inventory")
    hp.fresh(inv.captured_at,now)
    projects,prev,counts=hp.project_rows(read.projects,now)
    hosts=hp.reviewed_extra_hosts(extra_hosts)
    hp.require(inv.extra_hosts==tuple(sorted(hosts.items())),
               "source and current inventory host authority differ")
    pubs,pubrev,pubcounts=hp.publication_rows(read.publications,registry,now,extra_hosts=hosts)
    opts={catalog:{field:{v["name"]:i for i,v in options.items()}
                   for field,options in fields.items()} for catalog,fields in inv.options.items()}
    rows=[]
    for catalog,values in (("Projects",{f"github:{k}":v for k,v in projects.items()}),("Publications",pubs)):
        for key,fields in sorted(values.items()):
            props=hp.row_payload(fields,inv.targets[catalog],opts[catalog])
            rows.append({"catalog":catalog,"key":key,"properties":props,"digest":hp.digest(props)})
    plan={"expected_revision":hp.digest({"project":prev,"publication":pubs,"evidence":pubrev,
                                         "current_inventory":inv.metadata_digest,"option":inv.option_digest}),
          "targets":deepcopy(inv.targets),"rows":rows}
    plan["plan_digest"]=hp.digest(plan)
    validate_plan(plan)
    return plan,{"projects":counts,"publications":pubcounts,"planned_rows":len(rows),"writes":0}


@dataclass(frozen=True)
class ReviewedCurrentProposal:
    plan:dict
    counts:dict
    inventory_digest:str
    option_digest:str
    captured_at:datetime
    inventory_captured_at:datetime
    proof_digest:str


def assemble_current(first,second,registry,now,*,extra_hosts=None):
    """Two independent current normalizations + fresh public source reads.
    This is a new reviewed plan only; v1 seed ledger remains bound to seed.
    """
    try:
        hp.require(hp.uuid_text(first.acquisition_id)!=hp.uuid_text(second.acquisition_id),
                   "distinct current acquisitions required")
        a,ar=_prepare_current(first,registry,now,extra_hosts=extra_hosts)
        b,br=_prepare_current(second,registry,now,extra_hosts=extra_hosts)
        hp.require(a==b and ar==br,"current source/target snapshot changed")
        inv=second.inventory
        earliest=min(x for read in (first,second) for x in (
                     read.projects.captured_at,read.inventory.captured_at,
                     *(s.captured_at for s in read.publications)))
        proof_digest=hp.digest({"plan":b["plan_digest"],"inventory":inv.metadata_digest,
                                "options":inv.option_digest,"captured":earliest.isoformat(),
                                "inventory_captured":inv.captured_at.isoformat(),
                                "inventory_acquisition":inv.acquisition_digest})
        return ReviewedCurrentProposal(b,br,inv.metadata_digest,inv.option_digest,earliest,inv.captured_at,proof_digest)
    except hp.Blocked:raise
    except (TypeError,ValueError,AttributeError,KeyError):
        raise hp.Blocked("invalid current reconciliation snapshot") from None


def current_target_from(proposal,inventory,*,manual_page_ids=frozenset(),manual_ownership_verified=False,
                        eligibility_loss_verified=False):
    """Build pure planner input only from matched normalized read evidence.
    Caller separately attests exact two verified source snapshots.
    """
    hp.require(type(proposal) is ReviewedCurrentProposal and type(inventory) is CurrentInventory,
               "two-snapshot proposal required")
    plan=proposal.plan
    validate_plan(plan)
    hp.require(plan["targets"]==inventory.targets and proposal.inventory_digest==inventory.metadata_digest
               and inventory_digest(inventory)==inventory.metadata_digest
               and inventory_acquisition_digest(inventory)==inventory.acquisition_digest
               and proposal.option_digest==inventory.option_digest and
               isinstance(inventory.captured_at,datetime) and inventory.captured_at.utcoffset()==timedelta(0)
               and isinstance(proposal.captured_at,datetime) and proposal.captured_at.utcoffset()==timedelta(0)
               and proposal.inventory_captured_at==inventory.captured_at
               and proposal.captured_at<=inventory.captured_at and
               proposal.proof_digest==hp.digest({"plan":plan["plan_digest"],"inventory":inventory.metadata_digest,
                    "options":inventory.option_digest,"captured":proposal.captured_at.isoformat(),
                    "inventory_captured":inventory.captured_at.isoformat(),
                    "inventory_acquisition":inventory.acquisition_digest}),
               "current target does not match reviewed acquisition proof")
    t=CurrentTarget(captured_at=proposal.captured_at,revision=plan["expected_revision"],
                         targets=deepcopy(inventory.targets),pages=deepcopy(inventory.pages),
                         complete_archive_all=True,identities_verified=True,source_verified=True,
                         source_complete=True,owner_sharing_verified=inventory.owner_sharing_verified,
                         sharing_state=inventory.sharing_state,approved_sharing_state=inventory.approved_sharing_state,
                         public_safe_attested=inventory.public_safe_attested,sole_writer=inventory.sole_writer,
                         manual_page_ids=manual_page_ids,manual_ownership_verified=manual_ownership_verified,
                         source_eligibility_loss_verified=eligibility_loss_verified,
                         option_metadata_unchanged_verified=inventory.option_metadata_unchanged_verified)
    from scheduled_reconcile import target_observation_digest
    return t.__class__(**{**vars(t),"observation_digest":target_observation_digest(t)})
