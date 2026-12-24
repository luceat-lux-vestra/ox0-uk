from unittest import TestCase, main
from dataclasses import replace
from uuid import uuid5,NAMESPACE_URL
from publication_index import *

class IndexProtocol(TestCase):
    def setUp(self):
        self.registry={}
        self.inventories=[]
        for source,n in (("Blog",19),("EK",21),("R2A",4),("Books",0),("Research",0)):
            host=next(iter(HOSTS[source]));kind=sorted(KIND[source])[0]
            rows=[]
            for j in range(n):
                url=f"https://{host}/published/{j}"
                v=Published(source,url,f"Public item {j}",kind,"ko","2026-12-01T00:00:00Z",
                            "2026-12-23T00:00:00Z",("public topic",),f"guid-{j}" if source=="Blog" else None)
                if source!="Blog":self.registry[(source,url)]=str(uuid5(NAMESPACE_URL,url))
                rows.append(v)
            self.inventories.append(SourceInventory(source,True,tuple(x.canonical_url for x in rows),
                                                   tuple(rows),n==0))
    def test_complete_metadata_only_index(self):
        manifest,counts=publication_manifest(self.inventories,self.registry)
        self.assertEqual(counts,{"Blog":19,"EK":21,"R2A":4,"Books":0,"Research":0})
        self.assertEqual(len(manifest),44)
        self.assertTrue(all(set(x)==PUBLIC_FIELDS for x in manifest.values()))
        p=plan_publication_seed(True,True,True,(),manifest,digest(manifest))
        self.assertEqual(len(p["create"]),44)
        self.assertFalse(p["publish"])
    def test_publication_chronology_uses_instants_and_preserves_strings(self):
        b=self.inventories[0];v=b.records[0]
        published="2026-12-23T09:30:00+09:00"
        revised="2026-12-23T00:30:00Z"
        for later in (revised,"2026-12-23T00:30:00.000001Z"):
            fields=replace(v,published=published,revised=later).fields()
            self.assertEqual((fields["Published"],fields["Revised"]),(published,later))
        self.assertEqual(replace(v,published="",revised=revised).fields()["Published"],"")
        invalid=replace(v,published=published,revised="2026-12-23T09:29:59+09:00")
        with self.assertRaisesRegex(Blocked,"timestamps conflict"):
            invalid.fields()
        with self.assertRaisesRegex(Blocked,"timestamps conflict"):
            publication_manifest([replace(b,records=(invalid,*b.records[1:])),*self.inventories[1:]],self.registry)
        manifest,_=publication_manifest(self.inventories,self.registry)
        key=next(iter(manifest))
        manifest[key]=dict(manifest[key],Published=published,Revised=invalid.revised)
        with self.assertRaisesRegex(Blocked,"timestamps conflict"):
            plan_publication_seed(True,True,True,(),manifest,digest(manifest))
    def test_partial_feed_or_incomplete_source_cannot_claim_full(self):
        ek=self.inventories[1]
        for invalid in (replace(ek,records=ek.records[:10]),replace(ek,complete=False)):
            with self.assertRaises(Blocked):
                publication_manifest([self.inventories[0],invalid,*self.inventories[2:]], self.registry)
    def test_private_or_unexpected_url_blocks(self):
        r=self.inventories[2]
        for v in (replace(r.records[0],public_verified=False),
                  replace(r.records[0],canonical_url="https://private.example.test/draft")):
            changed=replace(r,records=(v,*r.records[1:]))
            with self.assertRaises(Blocked):
                publication_manifest([*self.inventories[:2],changed,*self.inventories[3:]],self.registry)
    def test_stable_ids_and_rename_require_reconciliation(self):
        with self.assertRaises(Blocked):
            publication_manifest(self.inventories,{})
        r=self.inventories[1]
        new=replace(r.records[0],canonical_url=r.records[0].canonical_url+"-renamed")
        changed=replace(r,records=(new,*r.records[1:]),authoritative_urls=(new.canonical_url,*r.authoritative_urls[1:]))
        with self.assertRaises(Blocked):
            publication_manifest([self.inventories[0],changed,*self.inventories[2:]],self.registry)
    def test_duplicate_native_identity_rejected(self):
        b=self.inventories[0]
        v=replace(b.records[1],native_id=b.records[0].native_id)
        with self.assertRaises(Blocked):
            publication_manifest([replace(b,records=(b.records[0],v,*b.records[2:])),*self.inventories[1:]],self.registry)
    def test_approved_evidence_hosts_only_and_slash_only_root_rejected(self):
        for source, host in (("Blog","blog.ox0.uk"),("EK","ek.ox0.uk"),("R2A","r2a.ox0.uk")):
            self.assertEqual(canonical(source,f"https://{host}/published/item/"),
                             f"https://{host}/published/item")
            for root in ("","/","///"):
                with self.subTest(source=source,root=root), self.assertRaises(Blocked):
                    canonical(source,f"https://{host}{root}")
        with self.assertRaises(Blocked):
            canonical("Blog","https://blog.example.test/published/item")
        with self.assertRaises(Blocked):
            canonical("EK","https://blog.ox0.uk/published/item")

    def test_unicode_url_registry_and_duplicate_aliases(self):
        src=self.inventories[1]
        original=src.records[0].canonical_url
        iri="https://ek.ox0.uk/concepts/한글"
        uri="https://ek.ox0.uk/concepts/%ED%95%9C%EA%B8%80"
        self.assertEqual(canonical("EK",iri),uri)
        self.assertEqual(canonical("EK",uri),uri)
        with self.assertRaises(Blocked):
            canonical("EK","https://ek.ox0.uk/concepts/%66ixture")
        new=replace(src.records[0],canonical_url=iri)
        changed=replace(src,records=(new,*src.records[1:]),
                        authoritative_urls=(uri,*src.authoritative_urls[1:]))
        inv=[self.inventories[0],changed,*self.inventories[2:]]
        registry=dict(self.registry)
        stable_id=registry.pop(("EK",original))
        # Legitimate literal Unicode key resolves to a single stable URL.
        registry[("EK",iri)]=stable_id
        manifest,_=publication_manifest(inv,registry)
        self.assertEqual(manifest[f"EK:registry:{stable_id}"]["Canonical URL"],uri)
        # Even duplicate equivalent mappings with equal IDs are ambiguous.
        registry[("EK",uri)]=stable_id
        with self.assertRaises(Blocked):
            publication_manifest(inv,registry)
        registry.pop(("EK",uri))
        duplicate=replace(src,records=(new,replace(src.records[1],canonical_url=uri),*src.records[2:]),
                          authoritative_urls=(iri,uri,*src.authoritative_urls[2:]))
        with self.assertRaises(Blocked):
            publication_manifest([self.inventories[0],duplicate,*self.inventories[2:]],registry)

    def test_no_release_assertion_is_not_silent_zero(self):
        with self.assertRaises(Blocked):
            publication_manifest([*self.inventories[:3],replace(self.inventories[3],explicit_empty_release=False),self.inventories[4]],self.registry)
    def test_no_publication_or_auto_adoption(self):
        m,_=publication_manifest(self.inventories,self.registry)
        for args in ((True,True,False,()),(True,False,True,()),(True,True,True,("existing",))):
            with self.assertRaises(Blocked):
                plan_publication_seed(*args,m,digest(m))
if __name__=="__main__":main()
