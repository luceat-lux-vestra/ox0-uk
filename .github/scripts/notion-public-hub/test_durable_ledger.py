import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from contextlib import closing
from unittest.mock import patch

from durable_ledger import (
    APPLICATION_ID, VERSION, MAX_DB_BYTES, SCHEMA, DurableLedger,
    Intent, Receipt, Blocked, event_digest,
)

PAGE1 = '00000000-0000-0000-0000-000000000001'
PAGE2 = '00000000-0000-0000-0000-000000000002'
I1 = Intent('Projects', 'private:fixture:1', 'a'*64, 'b'*64, 'c'*64)
I2 = Intent('Publications', 'private:fixture:2', 'a'*64, 'b'*64, 'd'*64)
HERE = Path(__file__).resolve().parent


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def child(code, path):
    return subprocess.run([sys.executable, '-c', code, str(path)], cwd=HERE,
                          text=True, capture_output=True, timeout=15)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.db = self.directory / 'seed.sqlite3'
        self.lock = Path(str(self.db) + '.lock')

    def create_complete(self):
        with DurableLedger.create(self.db) as ledger:
            ledger.write_intent(I1)
            ledger.write_receipt(Receipt(I1, PAGE1))

    def read_db(self, query, args=()):
        with closing(sqlite3.connect(self.db)) as db, db:
            return db.execute(query, args).fetchall()

    def blocked_open(self):
        with self.assertRaises(Blocked):
            with DurableLedger.open(self.db):
                self.fail('unexpected verified ledger')

    def test_create_open_and_readback_append_only(self):
        with DurableLedger.create(self.db) as ledger:
            self.assertTrue(ledger.private and ledger.durable and ledger.exclusive)
            self.assertEqual(ledger.receipts, {})
            self.assertIsNone(ledger.binding)
            self.assertFalse(ledger.initial_empty_confirmed)
            ledger.write_intent(I1)
            self.assertEqual(ledger.pending, I1)
            self.assertTrue(ledger.initial_empty_confirmed)
            ledger.write_receipt(Receipt(I1, PAGE1))
            self.assertEqual(ledger.receipts, {(I1.catalog, I1.key): Receipt(I1, PAGE1)})
            copies = ledger.receipts
            copies.clear()
            self.assertEqual(len(ledger.receipts), 1)
            self.assertIsNone(ledger.pending)
            self.assertEqual(ledger.binding, I1.plan_digest)
        self.assertFalse(ledger.private or ledger.durable or ledger.exclusive)
        for p in (self.db, self.lock):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            self.assertEqual(p.stat().st_nlink, 1)
        old = file_hash(self.db)
        with DurableLedger.open(self.db) as l:
            self.assertEqual(l.receipts, {(I1.catalog, I1.key): Receipt(I1, PAGE1)})
        self.assertEqual(file_hash(self.db), old)
        self.assertEqual(self.read_db('SELECT seq,kind,page_id FROM ledger_event ORDER BY seq'),
                         [(1,'intent',None), (2,'receipt',PAGE1)])

    def test_append_new_after_verified_receipt_reopen(self):
        self.create_complete()
        with DurableLedger.open(self.db) as ledger:
            ledger.write_intent(I2)
            ledger.write_receipt(Receipt(I2, PAGE2))
        with DurableLedger.open(self.db) as ledger:
            self.assertEqual(set(r.page_id for r in ledger.receipts.values()), {PAGE1, PAGE2})
            self.assertIsNone(ledger.pending)

    def test_create_refuses_existing_and_open_refuses_missing_without_artifacts(self):
        self.blocked_open()
        self.assertFalse(self.db.exists() or self.lock.exists())
        self.create_complete()
        before = file_hash(self.db)
        with self.assertRaises(Blocked):
            with DurableLedger.create(self.db):
                self.fail('overwrite')
        self.assertEqual(file_hash(self.db), before)

    def test_existing_unrelated_db_without_lock_not_initialized(self):
        self.db.write_bytes(b'unrelated')
        self.db.chmod(0o600)
        before = file_hash(self.db)
        self.blocked_open()
        with self.assertRaises(Blocked):
            with DurableLedger.create(self.db):
                self.fail('unexpected recreate')
        self.assertFalse(self.lock.exists())
        self.assertEqual(file_hash(self.db), before)

    def test_pending_open_inspect_only_even_exact_receipt(self):
        with DurableLedger.create(self.db) as ledger:
            ledger.write_intent(I1)
        before = file_hash(self.db)
        with DurableLedger.open(self.db) as ledger:
            self.assertEqual(ledger.pending, I1)
            with self.assertRaises(Blocked):
                ledger.write_receipt(Receipt(I1, PAGE1))
        with DurableLedger.open(self.db) as ledger:
            self.assertEqual(ledger.pending, I1)
            with self.assertRaises(Blocked):
                ledger.write_intent(I2)
        self.assertEqual(file_hash(self.db), before)
        self.assertEqual(self.read_db('SELECT kind FROM ledger_event'), [('intent',)])

    def test_duplicate_intent_and_plan_drift_no_append(self):
        self.create_complete()
        before = file_hash(self.db)
        for bad in (I1, replace(I2, plan_digest='e'*64), replace(I2, revision='f'*64)):
            with self.subTest(bad=bad.catalog):
                with DurableLedger.open(self.db) as l:
                    with self.assertRaises(Blocked):
                        l.write_intent(bad)
        self.assertEqual(file_hash(self.db), before)
        self.assertEqual(self.read_db('SELECT count(*) FROM ledger_event'), [(2,)])

    def test_duplicate_receipt_page_id_leaves_pending_and_poisoned(self):
        self.create_complete()
        with DurableLedger.open(self.db) as ledger:
            ledger.write_intent(I2)
            with self.assertRaises(Blocked):
                ledger.write_receipt(Receipt(I2, PAGE1))
            self.assertFalse(ledger.private)
            with self.assertRaises(Blocked):
                ledger.write_receipt(Receipt(I2, PAGE2))
        with DurableLedger.open(self.db) as l:
            self.assertEqual(l.pending, I2)
            self.assertEqual(len(l.receipts), 1)

    def test_lost_postcommit_readback_poisons_and_reopens_pending(self):
        with DurableLedger.create(self.db) as ledger:
            # Actual transaction commits, then inject a synthetic lost
            # acknowledgment in the readback boundary.
            with patch.object(ledger, '_snapshot', side_effect=Blocked('synthetic loss')):
                with self.assertRaises(Blocked):
                    ledger.write_intent(I1)
            self.assertFalse(ledger.exclusive)
            with self.assertRaises(Blocked):
                ledger.write_receipt(Receipt(I1, PAGE1))
        with DurableLedger.open(self.db) as l:
            self.assertEqual(l.pending, I1)
            self.assertEqual(l.receipts, {})

    def test_real_process_exclusive_lock_holds_for_entire_context(self):
        code = """from durable_ledger import DurableLedger,Blocked
import sys
try:
    with DurableLedger.open(sys.argv[1]) as l:
        assert l.exclusive
except Blocked:
    sys.exit(42)
sys.exit(0)
"""
        with DurableLedger.create(self.db) as ledger:
            ledger.write_intent(I1)
            self.assertEqual(child(code, self.db).returncode, 42)
            ledger.write_receipt(Receipt(I1, PAGE1))
            self.assertEqual(child(code, self.db).returncode, 42)
        self.assertEqual(child(code, self.db).returncode, 0)

    def test_real_crash_committed_intent_reopen_blocks_replay(self):
        code = f"""import os,sys
from durable_ledger import DurableLedger,Intent
with DurableLedger.create(sys.argv[1]) as l:
    l.write_intent(Intent('Projects','private:fixture:1',{'a'*64!r},{'b'*64!r},{'c'*64!r}))
    os._exit(23)
"""
        result = child(code, self.db)
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertFalse(Path(str(self.db)+'-journal').exists())
        with DurableLedger.open(self.db) as ledger:
            self.assertEqual(ledger.pending, I1)
            self.assertEqual(ledger.receipts, {})
            with self.assertRaises(Blocked):
                ledger.write_receipt(Receipt(I1, PAGE1))

    def test_real_crash_committed_receipt_reopens(self):
        code = f"""import os,sys
from durable_ledger import DurableLedger,Intent,Receipt
with DurableLedger.create(sys.argv[1]) as l:
    i=Intent('Projects','private:fixture:1',{'a'*64!r},{'b'*64!r},{'c'*64!r})
    l.write_intent(i)
    l.write_receipt(Receipt(i,{PAGE1!r}))
    os._exit(24)
"""
        result = child(code, self.db)
        self.assertEqual(result.returncode, 24, result.stderr)
        self.assertFalse(Path(str(self.db)+'-journal').exists())
        with DurableLedger.open(self.db) as l:
            self.assertIsNone(l.pending)
            self.assertEqual(l.receipts[(I1.catalog,I1.key)], Receipt(I1,PAGE1))

    def test_file_and_lock_symlink_hardlink_and_modes_rejected(self):
        self.create_complete()
        for path in (self.db, self.lock):
            with self.subTest(path=path.name):
                path.chmod(0o644)
                self.blocked_open()
                path.chmod(0o600)
                linked = path.with_suffix(path.suffix+'.extra')
                os.link(path, linked)
                self.blocked_open()
                linked.unlink()
                old = path.with_suffix(path.suffix+'.old')
                path.rename(old)
                path.symlink_to(old)
                self.blocked_open()
                path.unlink()
                old.rename(path)
        with DurableLedger.open(self.db) as l:
            self.assertEqual(len(l.receipts), 1)

    def test_directory_permission_and_private_directory_symlink_rejected(self):
        self.create_complete()
        self.directory.chmod(0o755)
        self.blocked_open()
        self.directory.chmod(0o700)
        with tempfile.TemporaryDirectory() as p:
            link = Path(p)/'alias'
            link.symlink_to(self.directory, target_is_directory=True)
            with self.assertRaises(Blocked):
                with DurableLedger.open(link/self.db.name):
                    self.fail('linked directory')

    def test_inode_replacement_during_run_blocks(self):
        self.create_complete()
        for path in (self.db,self.lock):
            with self.subTest(path=path.name), DurableLedger.open(self.db) as l:
                backup = path.with_suffix(path.suffix+'.backup')
                path.rename(backup)
                path.write_bytes(backup.read_bytes())
                path.chmod(0o600)
                try:
                    with self.assertRaises(Blocked):
                        _ = l.pending
                finally:
                    path.unlink()
                    backup.rename(path)

    def test_real_uncommitted_journal_crash_remains_owner_reconciliation_hold(self):
        with DurableLedger.create(self.db):
            pass
        code = f"""import os,sqlite3,sys
from durable_ledger import Intent,event_digest
db=sqlite3.connect(sys.argv[1],isolation_level=None)
db.execute('PRAGMA synchronous=EXTRA')
db.execute('BEGIN IMMEDIATE')
ledger_id,prev=db.execute('SELECT ledger_id,tail_hash FROM ledger_meta').fetchone()
i=Intent('Projects','private:fixture:1',{'a'*64!r},{'b'*64!r},{'c'*64!r})
h=event_digest(ledger_id,1,'intent',i,None,prev)
db.execute('INSERT INTO ledger_event VALUES (?,?,?,?,?,?,?,?,?,?)',
           (1,'intent',i.catalog,i.key,i.revision,i.plan_digest,i.field_digest,None,prev,h))
db.execute('UPDATE ledger_meta SET tail_seq=1,tail_hash=? WHERE singleton=1',(h,))
os._exit(25)
"""
        result = child(code, self.db)
        self.assertEqual(result.returncode, 25, result.stderr)
        journal = Path(str(self.db)+'-journal')
        self.assertTrue(journal.exists())
        before = (file_hash(self.db), file_hash(journal))
        self.blocked_open()
        self.assertEqual((file_hash(self.db), file_hash(journal)), before)

    def test_direct_property_guard_sanitizes_missing_identity_and_poisons(self):
        self.create_complete()
        for path, prop in ((self.db, 'private'), (self.lock, 'exclusive')):
            with self.subTest(prop=prop), DurableLedger.open(self.db) as l:
                moved = path.with_suffix(path.suffix+'.moved')
                path.rename(moved)
                try:
                    with self.assertRaises(Blocked) as result:
                        _ = getattr(l, prop)
                    self.assertNotIn(str(self.directory), str(result.exception))
                    self.assertNotIn(path.name, str(result.exception))
                    self.assertFalse(l.private)
                    self.assertFalse(l.exclusive)
                    self.assertIsNone(l._owned_intent)
                finally:
                    moved.rename(path)

    def test_sidecar_refusal_no_automatic_recovery_or_removal(self):
        self.create_complete()
        before = file_hash(self.db)
        for suffix in ('-journal','-wal','-shm'):
            side = Path(str(self.db)+suffix)
            side.write_bytes(b'synthetic unknown sidecar')
            self.blocked_open()
            self.assertEqual(side.read_bytes(), b'synthetic unknown sidecar')
            self.assertEqual(file_hash(self.db), before)
            side.unlink()

    def test_zero_corrupt_and_oversize_files_refused(self):
        self.lock.touch(mode=0o600)
        for data in (b'', b'x'*256):
            self.db.write_bytes(data)
            self.db.chmod(0o600)
            before = file_hash(self.db)
            self.blocked_open()
            self.assertEqual(file_hash(self.db), before)
        with self.db.open('wb') as f:
            f.truncate(MAX_DB_BYTES+1)
        self.blocked_open()

    def test_oversize_growth_detected_while_context_active(self):
        self.create_complete()
        with DurableLedger.open(self.db) as ledger:
            os.truncate(self.db, MAX_DB_BYTES+1)
            with self.assertRaises(Blocked):
                _ = ledger.pending
            self.assertFalse(ledger.private)

    def test_nondefault_journal_mode_rejected_without_mutating(self):
        self.create_complete()
        with closing(sqlite3.connect(self.db)) as db, db:
            self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
        # Ensure this tests the persisted journal-mode check, not merely
        # early refusal of sidecars left behind by an open fixture connection.
        self.assertFalse(any(Path(str(self.db)+x).exists() for x in ('-wal','-shm','-journal')))
        before = file_hash(self.db)
        self.blocked_open()
        self.assertEqual(file_hash(self.db), before)

    def test_unknown_version_extra_schema_and_partial_db_refused(self):
        self.create_complete()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('PRAGMA user_version=999')
        before = file_hash(self.db)
        self.blocked_open()
        self.assertEqual(file_hash(self.db), before)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(f'PRAGMA user_version={VERSION}')
            db.execute('CREATE TABLE unrelated (foo INTEGER)')
        self.blocked_open()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('DROP TABLE unrelated')
            db.execute('DROP TRIGGER meta_advance')
        self.blocked_open()

    def test_sql_update_delete_forbidden_by_append_only_triggers(self):
        self.create_complete()
        with closing(sqlite3.connect(self.db)) as db, db:
            for stmt in ("UPDATE ledger_event SET stable_key='changed' WHERE seq=1",
                         'DELETE FROM ledger_event WHERE seq=2', 'DELETE FROM ledger_meta'):
                with self.subTest(sql=stmt), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(stmt)
        with DurableLedger.open(self.db) as l:
            self.assertEqual(len(l.receipts), 1)

    def test_chain_tamper_detected_even_if_exact_schema_restored(self):
        self.create_complete()
        trigger = next(x[3] for x in SCHEMA if x[1]=='event_no_update')
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('DROP TRIGGER event_no_update')
            db.execute('UPDATE ledger_event SET field_digest=? WHERE seq=1', ('e'*64,))
            db.execute(trigger)
        self.blocked_open()

    def test_tail_truncation_detected_even_if_exact_schema_restored(self):
        self.create_complete()
        trigger = next(x[3] for x in SCHEMA if x[1]=='event_no_delete')
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('DROP TRIGGER event_no_delete')
            db.execute('DELETE FROM ledger_event WHERE seq=2')
            db.execute(trigger)
        self.blocked_open()

    def test_chain_valid_but_semantically_unmatched_receipt_detected(self):
        # Deliberately construct invalid but internally hashed synthetic data
        # via raw SQLite in a test, not through the durable public API.
        with DurableLedger.create(self.db):
            pass
        with closing(sqlite3.connect(self.db)) as db, db:
            ledger_id, prev = db.execute('SELECT ledger_id,tail_hash FROM ledger_meta').fetchone()
            h = event_digest(ledger_id, 1, 'receipt', I1, PAGE1, prev)
            db.execute('INSERT INTO ledger_event VALUES (?,?,?,?,?,?,?,?,?,?)',
                       (1,'receipt',I1.catalog,I1.key,I1.revision,I1.plan_digest,I1.field_digest,PAGE1,prev,h))
            db.execute('UPDATE ledger_meta SET tail_seq=1,tail_hash=? WHERE singleton=1',(h,))
        self.blocked_open()


if __name__ == '__main__':
    unittest.main()
