import unittest, copy
from dataclasses import replace
from xml.sax.saxutils import escape
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import uuid5,NAMESPACE_URL
import hub_projection as h
import source_assembly as a
import public_evidence as ev
from fake_seed_protocol import FakeSeedAdapter,FakeLedger,simulate,Fault
from test_hub_projection import NOW,uid,source_fixture,boundary_fixture

def doc(url,raw,mime="application/xml"):
    return a.PublicDocument(url,url,200,mime,NOW,True,True,raw.encode("utf-8"))

def sitemap(urls,idx=False):
    outer,inner=("sitemapindex","sitemap") if idx else ("urlset","url")
    return f'<{outer} xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'+''.join(
        f"<{inner}><loc>{escape(u)}</loc></{inner}>" for u in urls)+f"</{outer}>"

def head(url,title,lang="ko",dates=True):
    date_meta=('<meta property="article:published_time" content="2026-12-01T00:00:00Z">'
               '<meta property="article:modified_time" content="2026-12-02T00:00:00Z">') if dates else ""
    return doc(url,f'<html lang="{lang}"><head><title>{escape(title)}</title>'
               f'<meta property="og:title" content="{escape(title)}">'
               f'<link rel="canonical" href="{url}"><meta property="og:url" content="{url}">'
               +date_meta+'</head>',"text/html")

def rss(rows):
    return '<rss version="2.0"><channel><title>Fixture</title>'+''.join(
        f'<item><title>{escape(t)}</title><link>{u}</link><guid isPermaLink="false">{g}</guid>'
        '<pubDate>Tue, 01 Dec 2026 00:00:00 GMT</pubDate><description>BODY MUST NOT PROJECT</description></item>'
        for u,t,g in rows)+'</channel></rss>'

def raw_blog():
    urls=[f"https://blog.ox0.uk/fixture-ko-{j}/" for j in range(9)]+[f"https://blog.ox0.uk/fixture-en-{j}/" for j in range(10)]
    index=doc("https://blog.ox0.uk/sitemap.xml",sitemap(["https://blog.ox0.uk/sitemap-posts.xml",
           "https://blog.ox0.uk/sitemap-pages.xml","https://blog.ox0.uk/sitemap-authors.xml",
           "https://blog.ox0.uk/sitemap-tags.xml"],True))
    posts=doc("https://blog.ox0.uk/sitemap-posts.xml",sitemap(urls))
    raw_heads={u:head(u,("공개 자료 " if j<9 else "Public fixture ")+str(j), "ko-KR" if j<9 else "en")
               for j,u in enumerate(urls)}
    rows=[(u,("공개 자료 " if j<9 else "Public fixture ")+str(j),f"{j+1:024x}") for j,u in enumerate(urls)]
    # A historical feed may omit older posts; complete sitemap heads remain mandatory.
    feeds={"ko":doc("https://blog.ox0.uk/ko/rss/",rss(rows[:3]),"application/rss+xml"),
           "en":doc("https://blog.ox0.uk/en/rss/",rss(rows[9:13]),"application/rss+xml")}
    guids={ev.canonical("Blog",rows[0][0]):rows[0][2]}
    return index,posts,raw_heads,feeds,guids

def raw_quartz(source):
    domain=ev.HOSTS[source]
    if source=="EK":
        urls=[f"https://{domain}/{c}/fixture-{j}" for c in ("concepts","patterns","systems") for j in range(7)]
        nav=[f"https://{domain}/",f"https://{domain}/tags",*[f"https://{domain}/{c}" for c in ("concepts","patterns","systems")]]
        routes=None
    else:
        urls=[f"https://{domain}/fixture-exp-{j}" for j in range(4)]
        nav=[f"https://{domain}/",f"https://{domain}/tags"]
        routes={urlsplit(u).path:"article" for u in urls}
        routes.update({urlsplit(u).path:"navigation" for u in nav})
    sm=doc(f"https://{domain}/sitemap.xml",sitemap(urls+nav))
    heads={u:head(u,f"공개 노트 {j}","ko") for j,u in enumerate(urls)}
    return sm,heads,routes

def empty_release(source):
    repo="ox0-press" if source=="Books" else "ox0-research"
    urls=[f"https://raw.githubusercontent.com/{h.OWNER}/{repo}/main/{p}" for p in ("README.md","PUBLICATION.md")]
    documents={u:doc(u,"Synthetic reviewed explicit declaration: no released works.","text/plain") for u in urls}
    return a.declared_empty_release(source,documents,NOW,reviewed_empty=True,
                                    reviewed_document_digest=h.digest({u:sha256(d.raw).hexdigest() for u,d in documents.items()}))

def assembled_sources():
    index,posts,heads,feeds,guids=raw_blog()
    blog=a.build_blog(index,posts,heads,NOW,feeds=feeds,verified_guids=guids)
    ek_sm,ek_heads,ek_routes=raw_quartz("EK")
    r2a_sm,r2a_heads,r2a_routes=raw_quartz("R2A")
    return (blog,a.build_quartz("EK",ek_sm,ek_heads,NOW),
            a.build_quartz("R2A",r2a_sm,r2a_heads,NOW,r2a_routes=r2a_routes),
            empty_release("Books"),empty_release("Research"))

class SourceAdapterTests(unittest.TestCase):
    def test_transport_media_charset_agrees_with_public_utf8(self):
        sm,heads,routes=raw_quartz("EK")
        for charset in ("", "; charset=UTF-8", '; charset="utf-8"'):
            accepted=replace(sm,mime="application/xml"+charset)
            accepted_heads={u:replace(x,mime="text/html"+charset) for u,x in heads.items()}
            self.assertTrue(a.build_quartz("EK",accepted,accepted_heads,NOW).records)
        for suffix in ("; charset=windows-1252","; charset=UTF-16",
                       "; charset=UTF-8; charset=US-ASCII"):
            with self.subTest(suffix=suffix),self.assertRaises(h.Blocked):
                a.build_quartz("EK",replace(sm,mime="application/xml"+suffix),heads,NOW)
            with self.assertRaises(h.Blocked):
                a.build_quartz("EK",sm,{u:replace(x,mime="text/html"+suffix) for u,x in heads.items()},NOW)
    def test_explicit_mime_allowlist_preserves_encoding_contract(self):
        url="https://ek.ox0.uk/sitemap.xml"
        for media_type in ("text/html","text/xml","application/xml","application/rss+xml"):
            valid=doc(url,"Café",media_type+"; charset=UTF-8")
            with self.subTest(media_type=media_type):
                self.assertEqual(a.doc_digest(valid,url,"EK",NOW,mime={media_type}),sha256(valid.raw).hexdigest())
                with self.assertRaises(ev.Blocked):
                    a.doc_digest(replace(valid,mime=media_type+"; charset=US-ASCII"),url,"EK",NOW,mime={media_type})
        # Reviewed release policies retain exact byte-digest-only semantics.
        for media_type in ("text/plain","text/markdown","application/octet-stream"):
            opaque=doc(url,"Café",media_type+"; charset=ISO-8859-1")
            self.assertEqual(a.doc_digest(opaque,url,"EK",NOW,mime={media_type}),sha256(opaque.raw).hexdigest())
    def test_live_shape_root_slug_partial_locale_feed_full_19(self):
        i,p,heads,feeds,guids=raw_blog()
        b=a.build_blog(i,p,heads,NOW,feeds=feeds,verified_guids=guids)
        self.assertEqual(len(b.records),19)
        self.assertEqual(sum(x["native_id"] is not None for x in b.records),1)
        self.assertTrue(all("BODY MUST NOT PROJECT" not in repr(r) for r in b.records))
        self.assertEqual(sum(x["language"]=="ko-KR" for x in b.records),9)
    def test_blog_missing_or_conflicting_head_blocks(self):
        i,p,heads,feeds,g=raw_blog()
        broken=dict(heads);broken.pop(next(iter(broken)))
        with self.assertRaises(h.Blocked):a.build_blog(i,p,broken,NOW,feeds=feeds)
        broken=dict(heads);u=next(iter(broken));broken[u]=head(u,"conflicting title","ko")
        with self.assertRaises(h.Blocked):a.build_blog(i,p,broken,NOW,feeds=feeds)
    def test_parsed_head_closure_in_both_assembly_paths(self):
        i,p,blog_heads,feeds,guids=raw_blog()
        sm,quartz_heads,_=raw_quartz("EK")
        adapters=(
            ("Blog",blog_heads,lambda heads:a.build_blog(i,p,heads,NOW,feeds=feeds,verified_guids=guids)),
            ("EK",quartz_heads,lambda heads:a.build_quartz("EK",sm,heads,NOW)),
        )
        for source,heads,assemble in adapters:
            baseline=assemble(heads)
            url=next(iter(heads));original=heads[url]
            for closure in (b"</head >",b"</head\n>"):
                with self.subTest(source=source,closure=closure):
                    changed={**heads,url:replace(original,raw=original.raw.replace(b"</head>",closure))}
                    result=assemble(changed)
                    self.assertEqual(result.records,baseline.records)
                    self.assertNotEqual(result.evidence_digest,baseline.evidence_digest)
            for undelimited in (original.raw.removesuffix(b"</head>"),
                                original.raw+b" "*(ev.MAX_HEAD_BYTES-len(original.raw)+1)):
                with self.subTest(source=source,raw_size=len(undelimited)), self.assertRaises(h.Blocked):
                    assemble({**heads,url:replace(original,raw=undelimited)})
            bounded=replace(original,raw=original.raw+b" "*(ev.MAX_HEAD_BYTES-len(original.raw)))
            self.assertEqual(assemble({**heads,url:bounded}).records,baseline.records)

    def test_blog_sitemap_index_new_unknown_shard_blocks(self):
        i,p,heads,feeds,g=raw_blog()
        i=doc(i.requested_url,sitemap(["https://blog.ox0.uk/sitemap-posts.xml",
                                      "https://blog.ox0.uk/sitemap-posts-2.xml"],True))
        with self.assertRaises(h.Blocked):a.build_blog(i,p,heads,NOW,feeds=feeds)
    def test_blog_missing_feed_optional_but_missing_date_rejected(self):
        i,p,heads,feeds,g=raw_blog()
        b=a.build_blog(i,p,heads,NOW)
        self.assertEqual(len(b.records),19);self.assertTrue(all(x["native_id"] is None for x in b.records))
        bad=dict(heads);u=next(iter(bad));bad[u]=head(u,"공개 자료 0","ko",False)
        with self.assertRaises(h.Blocked):a.build_blog(i,p,bad,NOW)
    def test_public_response_redirect_or_incomplete_or_403_blocks(self):
        i,p,heads,feeds,g=raw_blog()
        for x in (replace(p,status=403),replace(p,anonymous=False),replace(p,complete=False),
                  replace(p,final_url="https://evil.example.test/index.xml"),replace(p,mime="text/html")):
            with self.assertRaises(h.Blocked):a.build_blog(i,x,heads,NOW,feeds=feeds)
    def test_r2a_no_implicit_route_classification(self):
        sm,heads,routes=raw_quartz("R2A")
        with self.assertRaises(h.Blocked):a.build_quartz("R2A",sm,heads,NOW)
        self.assertEqual(len(a.build_quartz("R2A",sm,heads,NOW,r2a_routes=routes).records),4)
    def test_oldest_document_capture_bound_cannot_be_refreshed_by_assembly(self):
        i,p,heads,feeds,g=raw_blog()
        old=NOW-h.timedelta(minutes=4,seconds=59)
        i=replace(i,captured_at=old)
        b=a.build_blog(i,p,heads,NOW,feeds=feeds)
        self.assertEqual(b.captured_at,old)
        with self.assertRaises(h.Blocked):
            h.fresh(b.captured_at,NOW+h.timedelta(seconds=2))
    def test_explicit_empty_release_digest_change_blocks(self):
        urls=[f"https://raw.githubusercontent.com/{h.OWNER}/ox0-press/main/{p}" for p in ("README.md","PUBLICATION.md")]
        documents={u:doc(u,"Synthetic reviewed no publications.","text/plain") for u in urls}
        digest=h.digest({u:sha256(d.raw).hexdigest() for u,d in documents.items()})
        a.declared_empty_release("Books",documents,NOW,reviewed_empty=True,reviewed_document_digest=digest)
        documents[urls[0]]=doc(urls[0],"Different public declaration.","text/plain")
        with self.assertRaises(h.Blocked):
            a.declared_empty_release("Books",documents,NOW,reviewed_empty=True,reviewed_document_digest=digest)

    def test_release_empty_not_inferred(self):
        with self.assertRaises(h.Blocked):a.declared_empty_release("Books",{},NOW,reviewed_empty=True)
        with self.assertRaises(h.Blocked):a.declared_empty_release("Research",{},NOW,reviewed_empty=False)

class EndToEndFake(unittest.TestCase):
    def plan(self):
        sources=assembled_sources()
        registry={(s.source,r["canonical_url"]):str(uuid5(NAMESPACE_URL,r["canonical_url"]))
                  for s in sources for r in s.records if r["native_id"] is None}
        first=h.HubRead(uid(301),source_fixture(),sources,boundary_fixture())
        second=replace(copy.deepcopy(first),acquisition_id=uid(302))
        return h.assemble(first,second,registry,NOW)
    def test_end_to_end_57_rows_fake_seed_and_complete_receipts(self):
        p,r=self.plan()
        self.assertEqual(r["publications"],{"Blog":19,"EK":21,"R2A":4,"Books":0,"Research":0})
        self.assertEqual(r["planned_rows"],57)
        adapter=FakeSeedAdapter(p); ledger=FakeLedger()
        default=simulate(p,adapter,ledger)
        self.assertEqual(default["mode"],"PLAN");self.assertEqual(adapter.create_calls,0)
        result=simulate(p,adapter,ledger,execute=True)
        self.assertEqual(result["confirmed"],57);self.assertEqual(result["create_calls"],57)
        self.assertFalse(result["published"])
        self.assertEqual(len(ledger.receipts),57)
        repeat=simulate(p,adapter,ledger,execute=True)
        self.assertEqual(repeat["create_calls"],0);self.assertEqual(repeat["confirmed"],57)

if __name__=="__main__":unittest.main()
