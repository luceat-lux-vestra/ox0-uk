"""Deterministic, offline public-hub seed candidate. No API client or writes.

Supplied snapshots must come from an independently authorized acquisition
layer. This module does not prove real authentication, public accessibility,
sharing or durable ownership. It produces exact private page-property plans
for a fake-only protocol; do not feed them into a live writer.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit, unquote, quote
import unicodedata
from uuid import UUID

OWNER = "luceat-lux-vestra"
PROJECT_SCHEMA = {"Name":"title","Repository":"url","Language":"rich_text","Kind":"select"}
PUBLICATION_SCHEMA = {"Title":"title","Source":"select","Kind":"select","Published":"date",
                      "Revised":"date","Language":"rich_text","Canonical URL":"url","Topics":"multi_select"}
PROJECT_KINDS = frozenset({"Original","Maintained fork"})
SOURCE_KINDS = {"Blog":frozenset({"Article"}),"EK":frozenset({"Knowledge"}),
                "R2A":frozenset({"Experiment","Research note"}),"Books":frozenset({"Book","Chapter"}),
                "Research":frozenset({"Paper","Preprint","Artifact"})}
SOURCES = frozenset(SOURCE_KINDS)
PUBLICATION_KINDS = frozenset.union(*SOURCE_KINDS.values())
KNOWN_HOSTS = {"Blog":{"blog.ox0.uk"},"EK":{"ek.ox0.uk"},"R2A":{"r2a.ox0.uk"}}
MAX_PROJECTS=25
MAX_PUBLICATIONS=1000
MAX_SOURCE=250
MAX_EP_ROWS=100
MAX_PUBLIC_REPOS=500
MAX_QUERY_PAGES=20
MAX_ROOT_CHILDREN=50
MAX_AGE=timedelta(minutes=5)
SHA=re.compile(r"[a-f0-9]{64}")
REPO=re.compile(r"[A-Za-z0-9_.-]+")
TOKEN=re.compile(r"[A-Za-z0-9._~%+!:-]{1,128}")
OPAQUE_GUID=re.compile(r"(?:[a-f0-9]{24}|[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})")
ISO_DATE=re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})")

class Blocked(ValueError):
    """Messages are fixed categories; do not interpolate private input."""


def require(condition, reason):
    if not condition:
        raise Blocked(reason)


def digest(obj):
    return sha256(json.dumps(obj, ensure_ascii=False,sort_keys=True,
                             separators=(",",":"),allow_nan=False).encode("utf-8")).hexdigest()


def is_sha(x):
    return isinstance(x,str) and SHA.fullmatch(x) is not None


def uuid_text(x):
    try:
        require(isinstance(x,str) and str(UUID(x))==x,"invalid target/ledger ID")
        return x
    except (TypeError,ValueError,AttributeError):
        raise Blocked("invalid target/ledger ID") from None


def fresh(value,now):
    require(isinstance(value,datetime) and value.utcoffset()==timedelta(0)
            and isinstance(now,datetime) and now.utcoffset()==timedelta(0)
            and timedelta(0)<=now-value<=MAX_AGE,"stale or future evidence")


def public_text(v, *, empty=False, max_len=500):
    require(isinstance(v,str) and (empty or bool(v.strip())) and v==v.strip()
            and len(v)<=max_len and all(not unicodedata.category(c).startswith("C") for c in v),
            "invalid public metadata")
    return v


def exact_public_date(v):
    if v in ("",None):
        return None
    try:
        v=public_text(v,max_len=64)
        require(ISO_DATE.fullmatch(v) is not None,"invalid date format")
        dt=datetime.fromisoformat(v.replace("Z","+00:00"))
        require(dt.utcoffset() is not None,"unverified date timezone")
        return dt.astimezone(timezone.utc).isoformat(timespec="auto").replace("+00:00","Z")
    except (ValueError,TypeError,OverflowError):
        raise Blocked("invalid public date") from None


def canonical_public_url(url,hosts):
    try:
        require(isinstance(url,str) and 0<len(url)<=2000,"invalid public URL")
        p=urlsplit(url)
        require(p.scheme=="https" and p.hostname in hosts and p.netloc==p.hostname
                and not p.query and not p.fragment and "?" not in url and "#" not in url
                and p.path.startswith("/") and p.path not in ("","/")
                and not any(c.isspace() or unicodedata.category(c).startswith("C") for c in url),
                "noncanonical public URL")
        require(re.search(r"%(?![0-9A-F]{2})",p.path) is None,"invalid URL escape")
        decoded=unquote(p.path,encoding="utf-8",errors="strict")
        escaped=[int(v,16) for v in re.findall(r"%([0-9A-F]{2})",p.path)]
        require(all(v==32 or v>=128 for v in escaped)
                and not any(x in (".","..","") for x in decoded.strip("/").split("/"))
                and "//" not in decoded and "\\" not in decoded
                and not any(unicodedata.category(c).startswith("C") for c in decoded)
                and decoded.count("/")==p.path.count("/"),"ambiguous public path")
        # Normalise literal Unicode and escaped UTF-8 to the same URI.
        path=quote(decoded,safe="/-._~!$&'()*+,;=:@").rstrip("/")
        result=f"https://{p.hostname}{path}"
        require(len(result)<=2000,"encoded public URL exceeds bound")
        return result
    except (ValueError,TypeError,AttributeError,UnicodeError):
        raise Blocked("invalid public URL") from None


@dataclass(frozen=True)
class ProjectRead:
    captured_at:datetime
    ep_complete:bool
    public_complete:bool
    anonymous:bool
    ep_refs:tuple[str,...]
    public_repos:tuple[dict,...]
    maintained_fork_ids:frozenset[int]
    # For first seed, traced reviewer-approved expected eligible repo IDs.
    expected_public_ids:frozenset[int]


def project_rows(p,now):
    fresh(p.captured_at,now)
    require(p.ep_complete is True and p.public_complete is True and p.anonymous is True,
            "incomplete/private project acquisition")
    require(0<len(p.ep_refs)<=MAX_EP_ROWS and len(p.public_repos)<=MAX_PUBLIC_REPOS,
            "project acquisition exceeds bound")
    require(all(type(i) is int and i>0 for i in p.maintained_fork_ids|p.expected_public_ids)
            and p.maintained_fork_ids.issubset(p.expected_public_ids),
            "invalid reviewed public identity set")
    refs={}
    for x in p.ep_refs:
        require(isinstance(x,str) and x.startswith(OWNER+"/") and
                REPO.fullmatch(x.split("/",1)[1]) is not None and x.split("/",1)[1] not in (".",".."),"invalid EP source identity")
        k=x.casefold()
        require(k not in refs,"ambiguous EP membership")
        refs[k]=x
    seen_ids=set();seen_names=set();out={};fork_excluded=0;ineligible=0;matched=set()
    for r in p.public_repos:
        require(isinstance(r,dict) and type(r.get("id")) is int and r["id"]>0 and
                isinstance(r.get("name"),str) and REPO.fullmatch(r["name"]) is not None and
                r["name"] not in (".","..") and r.get("full_name")==f'{OWNER}/{r["name"]}' and
                r.get("html_url")==f'https://github.com/{r["full_name"]}' and
                r.get("private") is False and r.get("visibility")=="public" and
                all(type(r.get(k)) is bool for k in ("archived","disabled","fork")),
                "anonymous repo metadata not verified public")
        k=r["full_name"].casefold()
        require(r["id"] not in seen_ids and k not in seen_names,"ambiguous public repo inventory")
        seen_ids.add(r["id"]);seen_names.add(k)
        if k not in refs:
            continue
        matched.add(k)
        if r["archived"] or r["disabled"]:
            ineligible+=1;continue
        if r["fork"] and r["id"] not in p.maintained_fork_ids:
            fork_excluded+=1;continue
        language=r.get("language")
        require(language is None or isinstance(language,str),"invalid public language")
        fields={"Name":public_text(r["name"],max_len=100),
                "Repository":r["html_url"],"Language":public_text(language or "",empty=True,max_len=100),
                "Kind":"Maintained fork" if r["fork"] else "Original"}
        out[r["id"]]=fields
    require(0<len(out)<=MAX_PROJECTS and set(out)==set(p.expected_public_ids),
            "selected public project scope changed")
    # Full EP membership digest stays private; aggregate report has counts only.
    rev={"ep_membership":digest(sorted(refs)),"eligible":out,
         "authorised_forks":sorted(p.maintained_fork_ids),
         "anonymous_public_identity":sorted((r["id"],r["full_name"].casefold(),
                    r["archived"],r["disabled"],r["fork"]) for r in p.public_repos)}
    counts={"eligible":len(out),"not_in_public_inventory":len(refs)-len(matched),
            "fork_excluded":fork_excluded,"other_ineligible":ineligible}
    return out,rev,counts


@dataclass(frozen=True)
class PublicationRead:
    source:str
    captured_at:datetime
    complete:bool
    anonymous:bool
    urls:tuple[str,...]
    # Public metadata records only, exact keys independent of raw HTML body.
    records:tuple[dict,...]
    evidence_digest:str
    declared_empty:bool=False


def reviewed_extra_hosts(extra_hosts=None):
    """Canonical, caller-reviewed release host authority; no discovery or network.

    Only the two explicitly reviewed release sources may add exact DNS hosts.
    Absence grants no release host. Format validation does not grant approval.
    """
    if extra_hosts is None:
        return {}
    require(isinstance(extra_hosts,dict) and set(extra_hosts)<={"Books","Research"},
            "unexpected publication host authority")
    out={}
    label=r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    host_pattern=re.compile(rf"(?:{label}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?")
    for source,hosts in extra_hosts.items():
        require(isinstance(hosts,(list,tuple,set,frozenset)) and len(hosts)<=50,
                "invalid reviewed release hosts")
        require(all(isinstance(host,str) and len(host)<=253 and host_pattern.fullmatch(host)
                    for host in hosts) and len(set(hosts))==len(hosts),
                "invalid or duplicate reviewed release host")
        out[source]=tuple(sorted(hosts))
    return out


def canonical_registry_keys(registry, source_hosts):
    """Normalize private reviewed registry URL keys without widening host scope.

    Both projection paths use their caller's explicit source host policy.
    Equivalent literal/escaped Unicode or trailing-slash keys cannot name
    different identities (even matching duplicate IDs require review).
    Registry values are validated for the matched row by the caller.
    """
    require(isinstance(registry,dict) and isinstance(source_hosts,dict),
            "invalid reviewed registry")
    normalized={}
    for key,identity in registry.items():
        require(isinstance(key,tuple) and len(key)==2 and isinstance(key[0],str)
                and key[0] in SOURCES,"invalid reviewed registry key")
        source,url=key
        ident=(source,canonical_public_url(url,source_hosts.get(source,())))
        require(ident not in normalized,"duplicate canonical registry URL")
        normalized[ident]=identity
    return normalized


def publication_rows(sources,registry,now,*,extra_hosts=None):
    require(len(sources)==len(SOURCES) and {x.source for x in sources}==SOURCES,
            "missing or duplicate public source")
    extra_hosts=reviewed_extra_hosts(extra_hosts)
    hosts={**KNOWN_HOSTS,**extra_hosts}
    registry=canonical_registry_keys(registry,hosts)
    out={};seen_urls=set();counts={};revisions={}
    required={"source","canonical_url","title","kind","language","published","revised","topics","native_id"}
    for s in sorted(sources,key=lambda x:x.source):
        fresh(s.captured_at,now)
        require(s.complete is True and s.anonymous is True and is_sha(s.evidence_digest)
                and len(s.urls)<=MAX_SOURCE and len(s.records)<=MAX_SOURCE,
                "incomplete public publication evidence")
        require(bool(s.urls) or (s.source in {"Books","Research"} and s.declared_empty is True),
                "unverified empty publication source")
        h=hosts.get(s.source,set())
        urls={canonical_public_url(u,h) for u in s.urls}
        require(len(urls)==len(s.urls) and len(s.records)==len(urls),
                "ambiguous or incomplete public publication coverage")
        matched=set()
        for record in s.records:
            require(isinstance(record,dict) and set(record)==required and record["source"]==s.source,
                    "unexpected public record schema")
            u=canonical_public_url(record["canonical_url"],h)
            require(u in urls and u not in matched and u not in seen_urls,"unexpected or duplicate publication URL")
            matched.add(u);seen_urls.add(u)
            require(record["kind"] in SOURCE_KINDS[s.source],"unapproved publication kind")
            topics=record["topics"]
            require(isinstance(topics,(list,tuple)) and len(topics)<=30,"invalid public topics")
            topics=[public_text(t,max_len=100) for t in topics]
            require(len({t.casefold() for t in topics})==len(topics),"ambiguous public topic")
            native=record["native_id"]
            if native is not None:
                require(isinstance(native,str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}",native)
                        and s.source in {"Blog","Books","Research"}
                        and (s.source!="Blog" or OPAQUE_GUID.fullmatch(native) is not None),
                        "unverified native publication ID")
                key=f"{s.source}:native:{native}"
            else:
                ident=uuid_text(registry.get((s.source,u)))
                key=f"{s.source}:registry:{ident}"
            require(key not in out,"duplicate stable publication identity")
            published=exact_public_date(record["published"]);revised=exact_public_date(record["revised"])
            if s.source in {"Blog","EK","R2A"}:
                require(published is not None and (s.source=="Blog" or revised is not None),
                        "missing verified publication timestamp")
            require(not (published and revised and datetime.fromisoformat(revised.replace("Z","+00:00"))<
                         datetime.fromisoformat(published.replace("Z","+00:00"))),
                    "publication timestamps conflict")
            fields={"Title":public_text(record["title"]),"Source":s.source,"Kind":record["kind"],
                    "Published":published,"Revised":revised,"Language":public_text(record["language"],max_len=50),
                    "Canonical URL":u,"Topics":sorted(topics)}
            out[key]=fields
        require(matched==urls,"incomplete public publication coverage")
        counts[s.source]=len(matched)
        revisions[s.source]={"evidence":s.evidence_digest,"urls":sorted(urls)}
    require(len(out)<=MAX_PUBLICATIONS,"publication catalog exceeds bound")
    return out,revisions,counts


@dataclass(frozen=True)
class QueryPage:
    cursor:str|None
    archive_status:str
    response:dict


def verified_pages(pages,source_id,max_rows,*,must_empty=True):
    require(0<len(pages)<=MAX_QUERY_PAGES,"query pagination missing or over bound")
    expected=None;seen=set();cursors=set()
    for idx, p in enumerate(pages):
        require(p.cursor==expected and p.archive_status=="all" and p.cursor not in cursors,
                "query cursor or archive verification mismatch")
        cursors.add(p.cursor)
        res=p.response
        require(isinstance(res,dict) and res.get("object")=="list" and
                type(res.get("has_more")) is bool and isinstance(res.get("results"),list)
                and len(res["results"])<=100,"incomplete target query shape")
        if "request_status" in res:
            status=res["request_status"]
            require(isinstance(status,dict) and status.get("type")=="complete"
                    and status.get("incomplete_reason") is None,"query incomplete marker")
        for row in res["results"]:
            require(isinstance(row,dict) and row.get("object")=="page" and row.get("in_trash") is False
                    and "public_url" in row and row["public_url"] is None
                    and row.get("parent")=={"type":"data_source_id","data_source_id":source_id},
                    "unverified private target page")
            page_id=uuid_text(row.get("id"))
            require(page_id not in seen,"duplicate target page")
            seen.add(page_id)
        require(len(seen)<=max_rows,"target inventory over bound")
        expected=res.get("next_cursor")
        if res["has_more"]:
            require(idx+1<len(pages) and isinstance(expected,str) and bool(expected),
                    "target inventory not complete")
        else:
            require(idx+1==len(pages) and expected is None,"invalid target query termination")
    require(not must_empty or not seen,"nonempty draft; no automatic adoption")
    return tuple(sorted(seen))


@dataclass(frozen=True)
class TargetRead:
    name:str
    database_id:str
    source_id:str
    database:dict
    source:dict
    pages:tuple[QueryPage,...]


@dataclass(frozen=True)
class BoundaryRead:
    captured_at:datetime
    landing_id:str
    landing:dict
    complete_children:bool
    children:tuple[dict,...]
    # Owner/maintainer confirms approved public-safe landing contents and new
    # draft (including no prior trash), current private sharing and sole writer.
    public_safe_attested:bool
    new_draft_attested:bool
    private_sharing_attested:bool
    sole_writer_attested:bool
    approved_root_block_ids:frozenset[str]
    targets:tuple[TargetRead,...]


def target_properties(b,now,*,must_empty=True):
    fresh(b.captured_at,now)
    landing_id=uuid_text(b.landing_id)
    l=b.landing
    require(l.get("object")=="page" and l.get("id")==landing_id and
            l.get("parent")=={"type":"workspace","workspace":True}
            and "public_url" in l and l["public_url"] is None and l.get("in_trash") is False,
            "unverified top-level private landing")
    require(all(x is True for x in (b.complete_children,b.public_safe_attested,b.new_draft_attested,
                                    b.private_sharing_attested,b.sole_writer_attested)),
            "missing draft/root-sharing/exclusive-writer attestation")
    require(len(b.targets)==2 and {t.name for t in b.targets}=={"Projects","Publications"},
            "missing separate catalog target")
    all_ids=[landing_id,*[x for t in b.targets for x in (uuid_text(t.database_id),uuid_text(t.source_id))]]
    require(len(set(all_ids))==5,"ambiguous catalog/root identity")
    require(len(b.children)<=MAX_ROOT_CHILDREN,"root children inventory over bound")
    ids=set();databases=set()
    for child in b.children:
        child_id=uuid_text(child.get("id"))
        typ=child.get("type")
        require(child.get("object")=="block" and child.get("in_trash") is False
                and child_id not in ids and child_id in b.approved_root_block_ids,
                "unapproved or duplicate landing block")
        ids.add(child_id)
        if typ=="child_database":
            databases.add(child_id)
        else:
            require(typ in {"heading_1","heading_2","heading_3","paragraph","divider"}
                    and child.get("has_children") is False,
                    "unexpected embedded/child page or nested content")
    require(ids==set(b.approved_root_block_ids) and databases=={t.database_id for t in b.targets},
            "incomplete/unapproved landing catalog children")
    targets={};options={}
    for t in sorted(b.targets,key=lambda t:t.name):
        d,s=t.database,t.source
        require(d.get("object")=="database" and d.get("id")==t.database_id
                and "public_url" in d and d["public_url"] is None and d.get("in_trash") is False
                and d.get("parent")=={"type":"page_id","page_id":landing_id}
                and isinstance(d.get("data_sources"),list)
                and [x.get("id") for x in d["data_sources"]]==[t.source_id],
                "unverified private catalog database")
        require(s.get("object")=="data_source" and s.get("id")==t.source_id and s.get("in_trash") is False
                and s.get("parent")=={"type":"database_id","database_id":t.database_id},
                "unverified catalog data source")
        schema=PROJECT_SCHEMA if t.name=="Projects" else PUBLICATION_SCHEMA
        props=s.get("properties")
        require(isinstance(props,dict) and set(props)==set(schema)
                and all(isinstance(v,dict) and v.get("type")==schema[k] for k,v in props.items()),
                "unexpected exact catalog schema")
        prop_ids={k:v.get("id") for k,v in props.items()}
        require(all(isinstance(v,str) and TOKEN.fullmatch(v) for v in prop_ids.values())
                and len(set(prop_ids.values()))==len(prop_ids),"ambiguous schema property IDs")
        opt={}
        for field,typ in schema.items():
            if typ not in {"select","multi_select"}:continue
            values=props[field].get(typ,{}).get("options")
            require(isinstance(values,list) and len(values)<=100,"invalid select options")
            names={}
            for x in values:
                require(isinstance(x,dict),"invalid select option")
                name=public_text(x.get("name"),max_len=100)
                ident=x.get("id")
                require(name not in names and isinstance(ident,str) and TOKEN.fullmatch(ident),
                        "ambiguous select option")
                names[name]=ident
            require(len(set(names.values()))==len(names) and len({k.casefold() for k in names})==len(names),
                    "ambiguous select options")
            expected=PROJECT_KINDS if t.name=="Projects" else (SOURCES if field=="Source" else PUBLICATION_KINDS)
            if field!="Topics":
                require(set(names)==set(expected),"unexpected select options")
            opt[field]=names
        verified_pages(t.pages,t.source_id,MAX_PROJECTS if t.name=="Projects" else MAX_PUBLICATIONS,must_empty=must_empty)
        targets[t.name]={"landing_id":landing_id,"database_id":t.database_id,"source_id":t.source_id,
                         "schema":schema.copy(),"properties":prop_ids}
        options[t.name]=opt
    # Hash full approved boundary evidence privately as well as identity.
    # A changed paragraph or linked block with the same ID must invalidate
    # the projection, without printing/copying any landing content.
    boundary_digest=digest({"landing":l,"children":b.children,
                            "catalogs":[(t.database,t.source) for t in sorted(b.targets,key=lambda t:t.name)]})
    return targets,options,{"landing":landing_id,"root_blocks":sorted(ids),"targets":targets,
                            "options":options,"boundary_evidence":boundary_digest}


def row_payload(fields,target,options):
    require(set(fields)==set(target["schema"]),"unexpected public fields")
    out={}
    for key,typ in target["schema"].items():
        v=fields[key]
        if typ in ("title","rich_text"):
            require(isinstance(v,str),"invalid text payload")
            payload=[{"text":{"content":v}}] if v else []
        elif typ=="url":
            require(isinstance(v,str),"invalid URL payload")
            payload=v
        elif typ=="select":
            require(v in options[key],"missing approved select option")
            payload={"id":options[key][v]}
        elif typ=="date":
            payload={"start":v} if v else None
        elif typ=="multi_select":
            require(isinstance(v,list) and all(x in options[key] for x in v),
                    "unapproved public topic select option")
            payload=[{"id":options[key][x]} for x in v]
        else:
            raise Blocked("unsupported property type")
        out[target["properties"][key]]={typ:payload}
    return out


@dataclass(frozen=True)
class HubRead:
    acquisition_id:str
    projects:ProjectRead
    publications:tuple[PublicationRead,...]
    boundary:BoundaryRead


def prepare(read,registry,now,*,extra_hosts=None):
    extra_hosts=reviewed_extra_hosts(extra_hosts)
    prows,prev,pcounts=project_rows(read.projects,now)
    pubs,pubrev,counts=publication_rows(read.publications,registry,now,extra_hosts=extra_hosts)
    targets,opts,trev=target_properties(read.boundary,now)
    revision=digest({"projects":prev,"publications":pubs,"publication_evidence":pubrev,
                     "target":trev,"release_hosts":extra_hosts})
    rows=[]
    for catalog,vals in (("Projects",{f"github:{k}":v for k,v in prows.items()}),("Publications",pubs)):
        for key,fields in sorted(vals.items()):
            props=row_payload(fields,targets[catalog],opts[catalog])
            rows.append({"catalog":catalog,"key":key,"properties":props,"digest":digest(props)})
    plan={"expected_revision":revision,"targets":targets,"rows":rows}
    plan["plan_digest"]=digest(plan)
    report={"projects":pcounts,"publications":counts,"planned_rows":len(rows),"writes":0,"publish":False}
    return plan,report


def assemble(first,second,registry,now,*,extra_hosts=None):
    """Two complete fresh independent snapshots must agree exactly.

    Equality includes private identity, complete normalized public evidence
    revisions, root boundaries, verified schema IDs and planned values.
    No network or mutation by design; output contains private operational
    IDs and is for local/fake or separately authorized review only.
    """
    try:
        require(uuid_text(first.acquisition_id)!=uuid_text(second.acquisition_id),
                "distinct acquisition receipts required")
        a,ar=prepare(first,registry,now,extra_hosts=extra_hosts)
        b,br=prepare(second,registry,now,extra_hosts=extra_hosts)
        require(a==b and ar==br,"public/target snapshot changed; stop")
        return b,br
    except Blocked:
        raise
    except (TypeError,KeyError,AttributeError,ValueError,OverflowError):
        raise Blocked("invalid snapshot shape; stop") from None


if __name__=="__main__":
    # Deliberately no CLI that accepts credentials or invokes a writer.
    print("PLAN_ONLY: use verified local snapshots with assemble(); no writes or publication")
