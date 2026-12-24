"""Pure offline public-index rehearsal. No clients, source writes or publication.
Input snapshots are synthetic, independently verified public source reports.
Visible values are metadata only; ledger retains stable identity privately.
"""
from dataclasses import dataclass
from public_date_contract import parse_public_iso
from uuid import UUID
from seed_plan import Blocked, require, digest
from hub_projection import (Blocked as ProjectionBlocked, KNOWN_HOSTS,
                            canonical_public_url, canonical_registry_keys)

SOURCES = ("Blog", "EK", "R2A", "Books", "Research")
# The parsed Blog/EK/R2A evidence and final projection use the same
# reviewed public hosts, not alternate example hosts. Books/Research retain
# their existing reserved fixture-only hosts; no actual new host authority.
HOSTS = {**{source: frozenset(hosts) for source, hosts in KNOWN_HOSTS.items()},
         "Books": frozenset({"books.example.test"}),
         "Research": frozenset({"research.example.test"})}
MAX_PER_SOURCE=250
MAX_INDEX=1000
PUBLIC_FIELDS=frozenset({"Title","Source","Kind","Published","Revised","Language","Canonical URL","Topics"})
KIND={"Blog":{"Article"}, "EK":{"Knowledge"}, "R2A":{"Experiment","Research note"},
      "Books":{"Book","Chapter"}, "Research":{"Paper","Preprint","Artifact"}}

def canonical(source,url):
    require(isinstance(source,str) and source in SOURCES and isinstance(url,str),
            "invalid source or URL")
    try:
        # Reuse the strict publication policy: reject a root (including
        # slash-only aliases) and ambiguous escapes; canonicalise literal
        # Unicode and its valid UTF-8 escaped representation identically.
        return canonical_public_url(url, HOSTS[source])
    except ProjectionBlocked:
        raise Blocked("noncanonical public URL") from None

def verified_date(v):
    if v in ("",None):return ""
    try:
        parse_public_iso(v)
    except (TypeError,ValueError,AttributeError,OverflowError):raise Blocked("invalid public date") from None
    return v

def verified_dates(published,revised):
    published=verified_date(published)
    revised=verified_date(revised)
    require(not (published and revised and parse_public_iso(revised)<parse_public_iso(published)),
            "publication timestamps conflict")
    return published,revised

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
        published,revised=verified_dates(self.published,self.revised)
        return {"Title":self.title,"Source":self.source,"Kind":self.kind,
                "Published":published,"Revised":revised,
                "Language":self.language,"Canonical URL":canonical(self.source,self.canonical_url),
                "Topics":sorted(set(self.topics))}

@dataclass(frozen=True)
class SourceInventory:
    source:str
    complete:bool
    authoritative_urls:tuple
    records:tuple[Published,...]
    explicit_empty_release:bool=False

def canonical_registry(registry):
    """Normalize reviewed URL keys before lookup; conflicting aliases block."""
    try:
        return canonical_registry_keys(registry, HOSTS)
    except ProjectionBlocked as error:
        # Shared helper uses only fixed category strings, not private values.
        raise Blocked(str(error)) from None


def publication_manifest(inventories,registry):
    """All source reports are required. Registry is a reviewed private
    canonical-URL -> stable UUID mapping for sources without a native ID.
    A rename needs explicit alias/identity reconciliation, not title matching.
    """
    require(len(inventories)==len(SOURCES) and {x.source for x in inventories}==set(SOURCES),
            "missing or duplicate source inventory")
    # All URL comparisons, including private registry lookup, occur after
    # the same canonical transformation. Do not silently choose an alias.
    registry=canonical_registry(registry)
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
    for v in manifest.values():
        verified_dates(v["Published"],v["Revised"])
    return {"create":tuple(manifest.items()),"publish":False}
