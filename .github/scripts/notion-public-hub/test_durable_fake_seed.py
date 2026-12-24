from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase,main
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256

from hub_projection import Blocked
from fake_seed_protocol import FakeSeedAdapter,Fault,FakeLedger,simulate,_simulate_checked
from durable_ledger import DurableLedger
from durable_fake_seed import simulate_durable
import test_source_assembly as source_fixtures
from test_fake_seed_protocol import make_plan,sign


class DurableIntegration(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"ledger.db"
        self.plan=make_plan()
    def test_end_to_end_57_receipts_persist_and_exact_rerun_noop(self):
        plan,_=source_fixtures.EndToEndFake().plan()
        adapter=FakeSeedAdapter(plan)
        with DurableLedger.create(self.path) as ledger:
            default=simulate_durable(plan,adapter,ledger)
            self.assertEqual(default["create_calls"],0)
            self.assertEqual(ledger.receipts,{})
            self.assertIsNone(ledger.binding)
            self.assertIsNone(ledger.pending)
            result=simulate_durable(plan,adapter,ledger,execute=True)
            self.assertEqual((result["confirmed"],result["create_calls"],result["live_notion_writes"]),(57,57,0))
            self.assertFalse(result["published"])
            self.assertEqual(len(ledger.receipts),57)
            orig=dict(ledger.receipts)
            remote_pages=adapter.snapshot()
        # New object for local and synthetic remote. No real Notion persistence.
        reopened=FakeSeedAdapter(plan,pages=remote_pages)
        with DurableLedger.open(self.path) as ledger:
            self.assertEqual(ledger.receipts,orig)
            rerun=simulate_durable(plan,reopened,ledger,execute=True)
            self.assertEqual(rerun["confirmed"],57)
            self.assertEqual(rerun["create_calls"],0)
            self.assertEqual(reopened.create_calls,0)
            self.assertEqual(ledger.receipts,orig)
    def test_default_plan_leaves_existing_database_bytes_and_chain_unchanged(self):
        with DurableLedger.create(self.path) as ledger:
            before=sha256(self.path.read_bytes()).hexdigest()
            adapter=FakeSeedAdapter(self.plan)
            result=simulate_durable(self.plan,adapter,ledger)
            self.assertEqual(result["create_calls"],0)
            self.assertEqual(ledger.receipts,{})
            self.assertIsNone(ledger.pending)
            self.assertEqual(sha256(self.path.read_bytes()).hexdigest(),before)
        with DurableLedger.open(self.path) as ledger:
            before=sha256(self.path.read_bytes()).hexdigest()
            simulate_durable(self.plan,FakeSeedAdapter(self.plan),ledger)
            self.assertEqual(sha256(self.path.read_bytes()).hexdigest(),before)
    def test_reopened_receipt_content_drift_stops_without_new_intent(self):
        adapter=FakeSeedAdapter(self.plan,fault=Fault("after_receipt","interrupt",1))
        with DurableLedger.create(self.path) as ledger:
            with self.assertRaises(Blocked):
                simulate_durable(self.plan,adapter,ledger,execute=True)
            page=adapter.snapshot()[0]
            prior=dict(ledger.receipts)
        altered=FakeSeedAdapter(self.plan,pages=[replace(page,properties={})])
        with DurableLedger.open(self.path) as ledger:
            with self.assertRaises(Blocked):
                simulate_durable(self.plan,altered,ledger,execute=True)
            self.assertEqual(altered.create_calls,0)
            self.assertEqual(ledger.receipts,prior)
            self.assertIsNone(ledger.pending)

    def test_known_receipt_interruption_resume_exact_unchanged(self):
        adapter=FakeSeedAdapter(self.plan,fault=Fault("after_receipt","interrupt",1))
        with DurableLedger.create(self.path) as ledger:
            with self.assertRaises(Blocked):
                simulate_durable(self.plan,adapter,ledger,execute=True)
            self.assertEqual(len(ledger.receipts),1)
            self.assertIsNone(ledger.pending)
            pages=adapter.snapshot()
        fresh=FakeSeedAdapter(self.plan,pages=pages)
        with DurableLedger.open(self.path) as ledger:
            result=simulate_durable(self.plan,fresh,ledger,execute=True)
            self.assertEqual((result["confirmed"],result["create_calls"]),(3,2))
            self.assertIsNone(ledger.pending)
    def test_unknown_ack_persisted_pending_blocks_replay_even_after_open(self):
        adapter=FakeSeedAdapter(self.plan,fault=Fault("create_after_insert","lost_response",1))
        with DurableLedger.create(self.path) as ledger:
            with self.assertRaises(Blocked):
                simulate_durable(self.plan,adapter,ledger,execute=True)
            pending=ledger.pending
            self.assertIsNotNone(pending)
            self.assertEqual(ledger.receipts,{})
            self.assertEqual(adapter.create_calls,1)
            pages=adapter.snapshot()
        for synthetic_remote in (pages,[]):
            fresh=FakeSeedAdapter(self.plan,pages=synthetic_remote)
            with DurableLedger.open(self.path) as ledger:
                self.assertEqual(ledger.pending,pending)
                with self.assertRaises(Blocked):
                    simulate_durable(self.plan,fresh,ledger,execute=True)
                self.assertEqual(fresh.create_calls,0)
                self.assertEqual(ledger.pending,pending)
    def test_pending_before_insert_never_replayed(self):
        adapter=FakeSeedAdapter(self.plan,fault=Fault("after_intent","interrupt",1))
        with DurableLedger.create(self.path) as ledger:
            with self.assertRaises(Blocked):
                simulate_durable(self.plan,adapter,ledger,execute=True)
            self.assertIsNotNone(ledger.pending)
            self.assertEqual(adapter.create_calls,0)
        with DurableLedger.open(self.path) as ledger:
            fresh=FakeSeedAdapter(self.plan)
            with self.assertRaises(Blocked):
                simulate_durable(self.plan,fresh,ledger,execute=True)
            self.assertEqual(fresh.create_calls,0)
    def test_known_receipt_requires_exact_fake_readback_and_original_plan(self):
        adapter=FakeSeedAdapter(self.plan,fault=Fault("after_receipt","interrupt",1))
        with DurableLedger.create(self.path) as ledger:
            with self.assertRaises(Blocked):
                simulate_durable(self.plan,adapter,ledger,execute=True)
            pages=adapter.snapshot()
        change=deepcopy(self.plan)
        change["expected_revision"]="e"*64
        sign(change)
        for plan,remote in ((self.plan,[]),(change,pages)):
            with DurableLedger.open(self.path) as ledger:
                fresh=FakeSeedAdapter(plan,pages=remote)
                with self.assertRaises(Blocked):
                    simulate_durable(plan,fresh,ledger,execute=True)
                self.assertEqual(fresh.create_calls,0)
                self.assertEqual(len(ledger.receipts),1)
    def test_concrete_fake_only_guard_at_all_entrypoints(self):
        class OtherAdapter(FakeSeedAdapter):pass
        with DurableLedger.create(self.path) as ledger:
            with self.assertRaises(Blocked):simulate_durable(self.plan,OtherAdapter(self.plan),ledger,execute=True)
            with self.assertRaises(Blocked):simulate(self.plan,FakeSeedAdapter(self.plan),ledger,execute=True)
            with self.assertRaises(Blocked):_simulate_checked(self.plan,object(),ledger,execute=True)
            with self.assertRaises(Blocked):simulate_durable(self.plan,FakeSeedAdapter(self.plan),FakeLedger(),execute=True)
            self.assertIsNone(ledger.pending)
            self.assertEqual(ledger.receipts,{})
        with self.assertRaises(Blocked):simulate_durable(self.plan,FakeSeedAdapter(self.plan),ledger,execute=True)
if __name__=="__main__":main()
