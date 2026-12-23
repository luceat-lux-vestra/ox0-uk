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
    def test_no_release_assertion_is_not_silent_zero(self):
        with self.assertRaises(Blocked):
            publication_manifest([*self.inventories[:3],replace(self.inventories[3],explicit_empty_release=False),self.inventories[4]],self.registry)
    def test_no_publication_or_auto_adoption(self):
        m,_=publication_manifest(self.inventories,self.registry)
        for args in ((True,True,False,()),(True,False,True,()),(True,True,True,("existing",))):
            with self.assertRaises(Blocked):
                plan_publication_seed(*args,m,digest(m))
if __name__=="__main__":main()
