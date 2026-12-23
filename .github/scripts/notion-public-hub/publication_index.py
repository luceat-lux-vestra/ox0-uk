"""Pure offline public-index rehearsal. No clients, source writes or publication.
Input snapshots are synthetic, independently verified public source reports.
Visible values are metadata only; ledger retains stable identity privately.
"""
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit
from uuid import UUID
from seed_plan import Blocked, require, digest

SOURCES = ("Blog", "EK", "R2A", "Books", "Research")
HOSTS = {"Blog": frozenset({"blog.example.test"}), "EK": frozenset({"ek.example.test"}),
         "R2A": frozenset({"r2a.example.test"}), "Books": frozenset({"books.example.test"}),
         "Research": frozenset({"research.example.test"})}
MAX_PER_SOURCE=250
MAX_INDEX=1000
PUBLIC_FIELDS=frozenset({"Title","Source","Kind","Published","Revised","Language","Canonical URL","Topics"})
KIND={"Blog":{"Article"}, "EK":{"Knowledge"}, "R2A":{"Experiment","Research note"},
      "Books":{"Book","Chapter"}, "Research":{"Paper","Preprint","Artifact"}}

def canonical(source,url):
    require(source in SOURCES and isinstance(url,str),"invalid source or URL")
    p=urlsplit(url)
    require(p.scheme=="https" and p.hostname in HOSTS[source] and p.netloc==p.hostname
            and not p.fragment and not p.query and p.path and p.path!="/",
            "noncanonical public URL")
    return f"https://{p.hostname}{p.path.rstrip('/')}"

def verified_date(v):
    if not v:return ""
    try:
        require(isinstance(v,str) and datetime.fromisoformat(v.replace("Z","+00:00")).tzinfo is not None,
                "invalid public date")
    except (TypeError,ValueError,AttributeError):raise Blocked("invalid public date") from None
    return v

@dataclass(frozen=True)
class Published:
    source:str
    canonical_url:str
    title:str
    kind:str
    language:str
    published:str=""
    revised:str=""
    topics:tuple=()
    native_id:str|None=None
    public_verified:bool=True

    def fields(self):
        require(self.public_verified is True and self.source in SOURCES
                and self.kind in KIND[self.source],"not verified public")
        require(all(isinstance(x,str) and x.strip() for x in (self.title,self.language)),
                "missing title/language")
        require(all(isinstance(t,str) for t in self.topics),"invalid public topics")
        return {"Title":self.title,"Source":self.source,"Kind":self.kind,
                "Published":verified_date(self.published),"Revised":verified_date(self.revised),
                "Language":self.language,"Canonical URL":canonical(self.source,self.canonical_url),
                "Topics":sorted(set(self.topics))}

@dataclass(frozen=True)
class SourceInventory:
    source:str
    complete:bool
    authoritative_urls:tuple
    records:tuple[Published,...]
    explicit_empty_release:bool=False

def publication_manifest(inventories,registry):
    """All source reports are required. Registry is a reviewed private
    canonical-URL -> stable UUID mapping for sources without a native ID.
    A rename needs explicit alias/identity reconciliation, not title matching.
    """
    require(len(inventories)==len(SOURCES) and {x.source for x in inventories}==set(SOURCES),
            "missing or duplicate source inventory")
    result={}; seen_urls=set()
    counts={}
    for i in inventories:
        require(i.complete is True and len(i.authoritative_urls)<=MAX_PER_SOURCE,
                "source incomplete or over bound")
        require(i.authoritative_urls or i.explicit_empty_release is True,
                "unverified empty source")
        urls=[canonical(i.source,u) for u in i.authoritative_urls]
        require(len(urls)==len(set(urls)),"duplicate source index URL")
        require(len(i.records)==len(urls),"metadata/index cardinality mismatch")
        rows={}
        for v in i.records:
            require(v.source==i.source,"source mismatch")
            f=v.fields();u=f["Canonical URL"]
            require(u in urls and u not in rows and u not in seen_urls,"unexpected/duplicate public item")
            if v.native_id is not None:
                require(isinstance(v.native_id,str) and v.native_id.strip(),"invalid native publication ID")
                ident=f"{i.source}:native:{v.native_id}"
            else:
                raw=registry.get((i.source,u))
                try: ident=f"{i.source}:registry:{UUID(raw)}"
                except (ValueError,TypeError,AttributeError):raise Blocked("missing verified stable publication ID") from None
            require(ident not in result,"duplicate stable publication ID")
            rows[u]=f;result[ident]=f;seen_urls.add(u)
        require(set(rows)==set(urls),"incomplete source coverage")
        counts[i.source]=len(rows)
    require(len(result)<=MAX_INDEX,"index over bound")
    return result,counts

def plan_publication_seed(target_verified,complete_inventory,unpublished,existing_rows,
                          manifest,reviewed_digest):
    require(target_verified is True and complete_inventory is True and unpublished is True,
            "target not verified private draft")
    require(not existing_rows,"nonempty publications draft; no auto adoption")
    require(len(manifest)<=MAX_INDEX and digest(manifest)==reviewed_digest,
            "stale reviewed publication manifest")
    require(all(set(v)==PUBLIC_FIELDS for v in manifest.values()),"unexpected publication fields")
    return {"create":tuple(manifest.items()),"publish":False}
