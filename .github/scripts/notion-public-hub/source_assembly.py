"""Construct public-only PublicationRead from bounded, externally acquired
read-only documents. No network/credential/Notion/remote operations.
"""
from dataclasses import dataclass,asdict,replace
from datetime import datetime
from hashlib import sha256
from urllib.parse import urlsplit
import hub_projection as h
import public_evidence as ev

@dataclass(frozen=True)
class PublicDocument:
    requested_url:str
    final_url:str
    status:int
    mime:str
    captured_at:datetime
    anonymous:bool
    complete:bool
    raw:bytes


def doc_digest(doc,expected,source,now,*,article=False,mime=None):
    h.fresh(doc.captured_at,now)
    h.require(doc.anonymous is True and doc.complete is True and doc.status==200
              and isinstance(doc.raw,bytes) and isinstance(doc.mime,str),
              "public document not independently verified")
    allowed_mime={"text/html"} if article else (mime or {"application/xml","text/xml","application/rss+xml"})
    media_type=doc.mime.split(";",1)[0].strip().lower()
    h.require(media_type in allowed_mime,"unexpected public document type")
    # XML/HTML interpretations use the UTF-8 evidence contract, regardless
    # of the caller's allowed MIME set. Opaque release bytes stay unchanged.
    if media_type in {"text/html","text/xml","application/xml"} or media_type.endswith("+xml"):
        ev.utf8_media_type(doc.mime, allowed_mime)
    if article:
        h.require(ev.canonical(source,doc.requested_url)==expected
                  and ev.canonical(source,doc.final_url)==expected,"public article redirect/identity mismatch")
        # The article parser called by article_heads verifies a parsed
        # closing head tag; byte matching would reject valid HTML whitespace.
        h.require(len(doc.raw)<=ev.MAX_HEAD_BYTES,"public page head over bound")
    else:
        h.require(doc.requested_url==doc.final_url==expected and urlsplit(expected).scheme=="https",
                  "public source endpoint redirect/identity mismatch")
        h.require(len(doc.raw)<=ev.MAX_BYTES,"public source document over bound")
    return sha256(doc.raw).hexdigest()


def article_heads(source,urls,heads,now):
    h.require(isinstance(heads,dict),"invalid public head inventory")
    canonical_heads={}
    for u,doc in heads.items():
        key=ev.canonical(source,u)
        h.require(key not in canonical_heads,"duplicate public article head")
        canonical_heads[key]=doc
    h.require(set(canonical_heads)==set(urls),"incomplete sitemap article head coverage")
    records={};digests={}
    for u in sorted(urls):
        doc=canonical_heads[u];digests[u]=doc_digest(doc,u,source,now,article=True)
        records[u]=(ev.parse_blog_head(u,doc.raw) if source=="Blog"
                    else ev.parse_quartz_head(source,u,doc.raw))
    return records,digests


def build_blog(index,posts,heads,now,*,feeds=None,verified_guids=None):
    try:
        index_url="https://blog.ox0.uk/sitemap.xml"
        post_url="https://blog.ox0.uk/sitemap-posts.xml"
        a=doc_digest(index,index_url,"Blog",now)
        child=set(ev.parse_sitemap("Blog",index.raw,index=True))
        expected={post_url,"https://blog.ox0.uk/sitemap-pages.xml",
                  "https://blog.ox0.uk/sitemap-authors.xml","https://blog.ox0.uk/sitemap-tags.xml"}
        # Current validated topology is one full posts sitemap. New post
        # shards/unknown index sections require an explicit adapter revision.
        h.require(post_url in child and child<=expected,"unexpected Blog sitemap topology")
        b=doc_digest(posts,post_url,"Blog",now)
        urls=ev.classify_sitemap("Blog",ev.parse_sitemap("Blog",posts.raw))
        h.require(bool(urls),"empty Blog post evidence")
        records,rdigests=article_heads("Blog",urls,heads,now)
        fd={}
        if feeds is not None:
            h.require(set(feeds)=={"ko","en"},"incomplete Blog locale feed evidence")
            for lang,doc in sorted(feeds.items()):
                fd[lang]=doc_digest(doc,f"https://blog.ox0.uk/{lang}/rss/","Blog",now)
            feed=ev.parse_blog_feeds(feeds["ko"].raw,feeds["en"].raw,urls,
                                     verified_guids=verified_guids)
            for x in feed:
                r=records[x.canonical_url]
                h.require(r.language.split("-")[0].casefold()==x.language
                          and r.title==x.title,"Blog feed/head metadata conflict")
                hp=h.exact_public_date(r.published);fp=h.exact_public_date(x.published)
                # RSS pubDate carries whole seconds; exact article-head
                # subsecond precision stays authoritative if present.
                h.require(hp is None or datetime.fromisoformat(hp.replace("Z","+00:00")).replace(microsecond=0)==
                          datetime.fromisoformat(fp.replace("Z","+00:00")).replace(microsecond=0),
                          "Blog feed/head publication date conflict")
                records[x.canonical_url]=replace(r,published=r.published or x.published,native_id=x.native_id)
        else:
            h.require(not verified_guids,"persistent GUID requires actual feed evidence")
        h.require(all(x.published for x in records.values()),
                  "missing verified Blog publication date")
        # Head date is authoritative for revision where present, feed only
        # enriches known published content. No date inferred from crawl.
        rows=tuple(asdict(records[u]) for u in sorted(urls))
        for r in rows:
            h.require(not (r["revised"] and datetime.fromisoformat(h.exact_public_date(r["revised"]).replace("Z","+00:00"))<
                           datetime.fromisoformat(h.exact_public_date(r["published"]).replace("Z","+00:00"))),
                      "Blog revision/publication conflict")
        evidence=h.digest({"index":a,"posts":b,"heads":rdigests,"feeds":fd,
                           "verified_guids":verified_guids or {}})
        # Preserve oldest actual acquisition, not assembly time, so a later
        # seed cannot extend evidence lifetime by rebuilding a snapshot.
        captured=min(d.captured_at for d in (index,posts,*heads.values(),*(feeds or {}).values()))
        return h.PublicationRead("Blog",captured,True,True,tuple(sorted(urls)),rows,evidence)
    except h.Blocked:
        raise
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
        raise h.Blocked("invalid or incomplete Blog public evidence") from None


def build_quartz(source,sitemap,heads,now,*,r2a_routes=None):
    try:
        h.require(source in {"EK","R2A"},"invalid public Quartz source")
        dom=ev.HOSTS[source]
        sm=doc_digest(sitemap,f"https://{dom}/sitemap.xml",source,now)
        all_urls=ev.parse_sitemap(source,sitemap.raw)
        urls=ev.classify_sitemap(source,all_urls,r2a_routes=r2a_routes)
        h.require(bool(urls),"empty public article route evidence")
        records,rdigests=article_heads(source,urls,heads,now)
        captured=min(d.captured_at for d in (sitemap,*heads.values()))
        return h.PublicationRead(source,captured,True,True,tuple(sorted(urls)),
             tuple(asdict(records[u]) for u in sorted(urls)),
             h.digest({"sitemap":sm,"heads":rdigests,"route_policy":r2a_routes or "EK-known-paths"}))
    except h.Blocked:
        raise
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
        raise h.Blocked("invalid or incomplete Quartz public evidence") from None


def declared_empty_release(source,documents,now,*,reviewed_empty,reviewed_document_digest=None):
    """Current verified zero declared releases only, not inferred from a 404
    or missing public index. Future released works need a separate reviewed
    public release-manifest adapter and approved canonical hosts.
    """
    try:
        h.require(source in {"Books","Research"} and reviewed_empty is True,
                  "missing explicit public empty release declaration")
        repo="ox0-press" if source=="Books" else "ox0-research"
        expected={f"https://raw.githubusercontent.com/{h.OWNER}/{repo}/main/README.md",
                  f"https://raw.githubusercontent.com/{h.OWNER}/{repo}/main/PUBLICATION.md"}
        h.require(isinstance(documents,dict) and set(documents)==expected,"incomplete public release policy evidence")
        values={}
        for u,doc in documents.items():
            values[u]=doc_digest(doc,u,source,now,mime={"text/plain","text/markdown","application/octet-stream"})
        require_digest=h.digest(values)
        h.require(h.is_sha(reviewed_document_digest) and reviewed_document_digest==require_digest,
                  "empty release declaration not bound to current public policy documents")
        captured=min(d.captured_at for d in documents.values())
        return h.PublicationRead(source,captured,True,True,(),(),h.digest(
              {"explicit_public_empty":True,"documents":values}),True)
    except h.Blocked:
        raise
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
        raise h.Blocked("invalid public release policy evidence") from None
