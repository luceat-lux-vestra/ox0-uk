import unittest
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from seed_plan import *

class SeedProtocol(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026,12,23,19,30,tzinfo=timezone.utc)
        self.records = tuple(PublicRepo(i, f"repo-{i}", f"https://github.com/{OWNER}/repo-{i}",
                                        "Python" if i!=1 else None, False, False, False, i==13)
                             for i in range(1,14))
        self.source = VerifiedSnapshot(self.now, True, True, self.records)
        self.ids=tuple(range(1,14))
        self.manifest=selected_public_manifest(self.ids,self.source,{13},self.now)
        self.target=TargetSnapshot(True, True, True, FIELDS, frozenset(KINDS), ())
        self.digest=digest(self.manifest)
    def test_first_seed_13_public_fields_only(self):
        p=plan_seed(self.target,self.manifest,self.digest)
        self.assertEqual(len(p["create"]),13)
        self.assertEqual(sum(v["Kind"]=="Maintained fork" for _,v in p["create"]),1)
        self.assertTrue(all(set(v)==set(FIELDS) for _,v in p["create"]))
        self.assertFalse(p["publish"])
        self.assertFalse(p["archive"])
    def test_source_privacy_and_missing_and_staleness(self):
        for changed in (
            replace(self.source, anonymous=False),
            replace(self.source, complete=False),
            replace(self.source, captured_at=self.now-timedelta(minutes=6)),
            replace(self.source, repo_records=self.records[1:]),
            replace(self.source, repo_records=(replace(self.records[0],private=True),)+self.records[1:]),
            replace(self.source, repo_records=(replace(self.records[0],archived=True),)+self.records[1:]),
            replace(self.source, repo_records=self.records+(self.records[-1],))):
            with self.subTest(changed=changed), self.assertRaises(Blocked):
                selected_public_manifest(self.ids,changed,{13},self.now)
    def test_fixture_planner_is_not_portfolio_owner_admission(self):
        changed=replace(self.records[0],url="https://github.com/other-example-owner/repo-1")
        with self.assertRaises(Blocked):
            selected_public_manifest(self.ids,replace(self.source,repo_records=(changed,*self.records[1:])),{13},self.now)
        manifest=dict(self.manifest)
        manifest[1]=dict(manifest[1],Repository=changed.url)
        with self.assertRaises(Blocked):
            plan_seed(self.target,manifest,digest(manifest))
    def test_fork_approval_required(self):
        with self.assertRaises(Blocked):
            selected_public_manifest(self.ids,self.source,set(),self.now)
    def test_wrong_target_nonempty_schema_or_public_stops(self):
        for t in (replace(self.target,identity_verified=False),
                  replace(self.target,complete_archive_all=False),
                  replace(self.target,draft=False),
                  replace(self.target,schema={**FIELDS,"Private":"rich_text"}),
                  replace(self.target,rows=(("page-1",self.manifest[1]),))):
            with self.subTest(t=t), self.assertRaises(Blocked):
                plan_seed(t,self.manifest,self.digest)
    def test_manifest_digest_drift_stops(self):
        with self.assertRaises(Blocked):
            plan_seed(self.target,self.manifest,"bad")
    def complete_fixture(self):
        rows=tuple((f"page-{i}",v) for i,v in self.manifest.items())
        ledger={i:Receipt(f"page-{i}",digest(v)) for i,v in self.manifest.items()}
        return replace(self.target, draft=False,rows=rows),ledger
    def test_repeat_noop(self):
        t,r=self.complete_fixture()
        self.assertEqual(plan_recurrence(t,self.manifest,r),
                         {"create":(),"update":(),"archive":(),"publish":False})
    def test_known_owned_update_and_new_create(self):
        t,r=self.complete_fixture()
        m=dict(self.manifest)
        m[1]=dict(m[1],Language="Rust")
        m[14]={"Name":"repo-14","Repository":f"https://github.com/{OWNER}/repo-14",
               "Language":"Rust","Kind":"Original"}
        p=plan_recurrence(t,m,r)
        self.assertEqual(len(p["create"]),1)
        self.assertEqual(len(p["update"]),1)
        self.assertFalse(p["publish"])
    def test_recurrence_preserves_verified_url_ownership(self):
        target, receipts = self.complete_fixture()
        renamed = dict(self.manifest)
        renamed[1] = dict(renamed[1], Name="renamed-repo",
                          Repository=f"https://github.com/{OWNER}/renamed-repo")
        plan = plan_recurrence(target, renamed, receipts)
        self.assertEqual(plan["update"], ((1, receipts[1].page_id, renamed[1]),))
        self.assertEqual(plan["create"], ())
        same_identity = dict(self.manifest)
        same_identity[1] = dict(same_identity[1], Name="REPO-1",
                                Repository=f"https://github.com/{OWNER}/REPO-1")
        self.assertEqual(len(plan_recurrence(target, same_identity, receipts)["update"]), 1)
        for changed_identity in (2, 14):
            changed = dict(renamed)
            changed[changed_identity] = dict(self.manifest[1], Name="Repo-1",
                                            Repository=f"https://github.com/{OWNER}/Repo-1")
            with self.subTest(identity=changed_identity), self.assertRaisesRegex(
                    Blocked, "canonical URL claims another repository identity"):
                plan_recurrence(target, changed, receipts)

    def test_unknown_insert_and_manual_edits_block(self):
        t,r=self.complete_fixture()
        with self.assertRaises(Blocked):
            plan_recurrence(t,self.manifest,r,uncertain_insert=True)
        with self.assertRaises(Blocked):
            plan_recurrence(t,self.manifest,{k:v for k,v in r.items() if k!=1})
        changed=(("page-1",dict(t.rows[0][1],Language="manual edit")),)+t.rows[1:]
        with self.assertRaises(Blocked):
            plan_recurrence(replace(t,rows=changed),self.manifest,r)
    def test_removed_previously_public_requires_suspend(self):
        t,r=self.complete_fixture()
        with self.assertRaisesRegex(Blocked,"suspend public catalog"):
            plan_recurrence(t,{k:v for k,v in self.manifest.items() if k!=1},r)
    def test_excess_bound_and_duplicates_fail(self):
        t,r=self.complete_fixture()
        with self.assertRaises(Blocked):
            plan_recurrence(replace(t,rows=t.rows+(t.rows[0],)),self.manifest,r)
        with self.assertRaises(Blocked):
            selected_public_manifest(self.ids+(1,),self.source,{13},self.now)

if __name__=="__main__":
    unittest.main()
