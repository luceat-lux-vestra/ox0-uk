"""Owner-local SQLite ledger rehearsal; no Notion, network or external writer.

The caller supplies a dedicated existing 0700 directory and explicitly creates
or opens a file. The advisory flock coordinates cooperating processes for the
whole context; POSIX modes, inode and ownership are checked. This is not a
tamper-proof externally anchored audit log, ACL verifier or storage guarantee
against hardware failure/privileged/same-user hostile processes. A reopened
pending intent is inspectable, never automatically finalized or retried.
"""
from dataclasses import asdict, dataclass
import fcntl
import os
from pathlib import Path
import re
import sqlite3
import stat
from uuid import uuid4

from fake_seed_protocol import Intent, Receipt, CATALOGS, MAX_ROWS, is_uuid, is_digest, nonempty_token
from hub_projection import Blocked, digest, require

VERSION = 1
APPLICATION_ID = 0x4E4C4447
MAX_EVENTS = 2 * sum(MAX_ROWS.values())
MAX_DB_BYTES = 64 * 1024 * 1024
FILENAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')
SIDECARS = ('-journal', '-wal', '-shm')

# SQL strings are immutable versioned schema evidence. No SQL is derived
# from input data, and all event content uses bound parameters.
SCHEMA = (
    ('table', 'ledger_meta', 'ledger_meta', f"""CREATE TABLE ledger_meta (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1),
 version INTEGER NOT NULL CHECK(version={VERSION}),
 ledger_id TEXT NOT NULL,
 tail_seq INTEGER NOT NULL CHECK(tail_seq>=0 AND tail_seq<={MAX_EVENTS}),
 tail_hash TEXT NOT NULL
) STRICT"""),
    ('table', 'ledger_event', 'ledger_event', f"""CREATE TABLE ledger_event (
 seq INTEGER PRIMARY KEY CHECK(seq>=1 AND seq<={MAX_EVENTS}),
 kind TEXT NOT NULL CHECK(kind IN ('intent','receipt')),
 catalog TEXT NOT NULL CHECK(catalog IN ('Projects','Publications')),
 stable_key TEXT NOT NULL,
 revision TEXT NOT NULL,
 plan_digest TEXT NOT NULL,
 field_digest TEXT NOT NULL,
 page_id TEXT UNIQUE,
 previous_hash TEXT NOT NULL,
 event_hash TEXT NOT NULL UNIQUE,
 UNIQUE(kind,catalog,stable_key),
 CHECK((kind='intent' AND page_id IS NULL) OR (kind='receipt' AND page_id IS NOT NULL))
) STRICT"""),
    ('trigger', 'event_no_update', 'ledger_event', """CREATE TRIGGER event_no_update
BEFORE UPDATE ON ledger_event BEGIN
 SELECT RAISE(ABORT,'immutable ledger event');
END"""),
    ('trigger', 'event_no_delete', 'ledger_event', """CREATE TRIGGER event_no_delete
BEFORE DELETE ON ledger_event BEGIN
 SELECT RAISE(ABORT,'immutable ledger event');
END"""),
    ('trigger', 'event_append', 'ledger_event', """CREATE TRIGGER event_append
BEFORE INSERT ON ledger_event
WHEN NOT EXISTS(SELECT 1 FROM ledger_meta
 WHERE singleton=1 AND NEW.seq=tail_seq+1 AND NEW.previous_hash=tail_hash)
BEGIN
 SELECT RAISE(ABORT,'noncontiguous ledger append');
END"""),
    ('trigger', 'meta_no_insert', 'ledger_meta', """CREATE TRIGGER meta_no_insert
BEFORE INSERT ON ledger_meta WHEN EXISTS(SELECT 1 FROM ledger_meta)
BEGIN
 SELECT RAISE(ABORT,'immutable ledger identity');
END"""),
    ('trigger', 'meta_no_delete', 'ledger_meta', """CREATE TRIGGER meta_no_delete
BEFORE DELETE ON ledger_meta BEGIN
 SELECT RAISE(ABORT,'immutable ledger identity');
END"""),
    ('trigger', 'meta_advance', 'ledger_meta', """CREATE TRIGGER meta_advance
BEFORE UPDATE ON ledger_meta
WHEN NEW.singleton<>OLD.singleton OR NEW.version<>OLD.version OR NEW.ledger_id<>OLD.ledger_id
 OR NEW.tail_seq<>OLD.tail_seq+1
 OR NOT EXISTS(SELECT 1 FROM ledger_event WHERE seq=NEW.tail_seq
  AND previous_hash=OLD.tail_hash AND event_hash=NEW.tail_hash)
BEGIN
 SELECT RAISE(ABORT,'noncontiguous ledger head');
END"""),
)

AUTO_SCHEMA = tuple(('index', f'sqlite_autoindex_ledger_event_{i}', 'ledger_event', None)
                    for i in range(1, 4))
EXPECTED_SCHEMA = sorted(SCHEMA + AUTO_SCHEMA, key=lambda row: (row[0], row[1]))


@dataclass(frozen=True)
class State:
    ledger_id: str
    tail_seq: int
    tail_hash: str
    binding: str | None
    revision: str | None
    pending: Intent | None
    receipts: dict


def genesis(ledger_id):
    return digest({'ledger_id': ledger_id, 'version': VERSION, 'genesis': True})


def event_digest(ledger_id, seq, kind, intent, page_id, previous):
    return digest({'ledger_id': ledger_id, 'version': VERSION, 'seq': seq, 'kind': kind,
                   'intent': asdict(intent), 'page_id': page_id, 'previous_hash': previous})


def validate_intent(i):
    require(type(i) is Intent and isinstance(i.catalog, str) and i.catalog in CATALOGS
            and nonempty_token(i.key) and is_digest(i.revision)
            and is_digest(i.plan_digest) and is_digest(i.field_digest),
            'invalid synthetic intent')


def valid_dir(s):
    return stat.S_ISDIR(s.st_mode) and stat.S_IMODE(s.st_mode) == 0o700 and s.st_uid == os.geteuid()


def valid_file(s):
    return (stat.S_ISREG(s.st_mode) and stat.S_IMODE(s.st_mode) == 0o600
            and s.st_uid == os.geteuid() and s.st_nlink == 1)


def same_inode(a, b):
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


class DurableLedger:
    """Use only explicit classmethods create/open with a context manager.

    New paths are O_EXCL; existing paths are never initialized. No default
    path, no mutation on inspection, no adoption/recovery of a reopened intent.
    Private/durable/exclusive are assertions about this local rehearsal only.
    """
    def __init__(self, path, *, create):
        require(isinstance(path, (str, os.PathLike)), 'explicit local ledger path required')
        try:
            self.path = Path(path)
        except (TypeError, ValueError):
            raise Blocked('invalid ledger path') from None
        require(self.path.is_absolute() and '..' not in self.path.parts
                and bool(FILENAME.fullmatch(self.path.name))
                and not self.path.name.endswith(SIDECARS + (".lock",)),
                'explicit absolute ordinary ledger path required')
        self._create = create
        self._dir_fd = None
        self._db_fd = None
        self._lock_fd = None
        self._conn = None
        self._pid = None
        self._active = False
        self._entered = False
        self._poisoned = False
        # Recovery authority never survives a context or an ambiguous commit.
        self._owned_intent = None

    @classmethod
    def create(cls, path):
        return cls(path, create=True)

    @classmethod
    def open(cls, path):
        return cls(path, create=False)

    def _sidecars_absent(self):
        for suffix in SIDECARS:
            try:
                os.stat(self.path.name + suffix, dir_fd=self._dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise Blocked('unexpected SQLite sidecar; owner reconciliation required')

    def _identity(self, *, sidecars=True):
        require(self._pid == os.getpid() and self._dir_fd is not None
                and self._db_fd is not None and self._lock_fd is not None,
                'ledger context not owned by current process')
        d = os.fstat(self._dir_fd)
        current_dir = os.stat(self.path.parent, follow_symlinks=False)
        require(valid_dir(d) and valid_dir(current_dir) and same_inode(d, current_dir),
                'ledger directory identity or mode changed')
        f = os.fstat(self._db_fd)
        current_file = os.stat(self.path.name, dir_fd=self._dir_fd, follow_symlinks=False)
        require(valid_file(f) and valid_file(current_file) and same_inode(f, current_file)
                and 0 <= f.st_size <= MAX_DB_BYTES and current_file.st_size == f.st_size,
                'ledger file identity, ownership, mode, size or links changed')
        locked = os.fstat(self._lock_fd)
        current_lock = os.stat(self.path.name + '.lock', dir_fd=self._dir_fd, follow_symlinks=False)
        require(valid_file(locked) and valid_file(current_lock)
                and same_inode(locked, current_lock) and locked.st_size == 0
                and not same_inode(locked, f), 'ledger lock identity or mode changed')
        if sidecars:
            # Conservative: do not silently recover an unknown/uncommitted
            # hot journal in this rehearsal. Successful DELETE/EXTRA commits
            # have no journal and can be reopened even after process exit.
            self._sidecars_absent()

    def _close(self):
        same_process = self._pid == os.getpid()
        # Never explicitly unlock an inherited shared open-file description.
        if self._conn is not None and same_process:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
        self._conn = None
        if self._db_fd is not None:
            try:
                os.close(self._db_fd)
            except OSError:
                pass
            self._db_fd = None
        if self._lock_fd is not None:
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None
        if self._dir_fd is not None:
            try:
                os.close(self._dir_fd)
            except OSError:
                pass
            self._dir_fd = None
        self._active = False
        self._owned_intent = None

    def __enter__(self):
        require(not self._entered, 'ledger context cannot be reused')
        self._entered = True
        self._pid = os.getpid()
        try:
            self._dir_fd = os.open(self.path.parent,
                                  os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            d = os.fstat(self._dir_fd)
            root = os.stat(self.path.parent, follow_symlinks=False)
            require(valid_dir(d) and valid_dir(root) and same_inode(d, root),
                    'owner-only private ledger directory required')
            # Canonicalize the verified directory (macOS /tmp and /var
            # may be ordinary system aliases; the private final directory
            # itself was opened no-follow and matched by inode).
            resolved = self.path.parent.resolve(strict=True)
            require(same_inode(d, os.stat(resolved, follow_symlinks=False)),
                    'ledger directory changed while resolving')
            self.path = resolved / self.path.name
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
            lock_name = self.path.name + '.lock'
            if self._create:
                self._sidecars_absent()
                # Fail without creating a lock next to an existing database.
                for name in (self.path.name, lock_name):
                    try:
                        os.stat(name, dir_fd=self._dir_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    raise Blocked('explicit new ledger and lock must not already exist')
                self._lock_fd = os.open(lock_name, flags | os.O_CREAT | os.O_EXCL,
                                        0o600, dir_fd=self._dir_fd)
                os.fchmod(self._lock_fd, 0o600)
            else:
                initial = os.stat(lock_name, dir_fd=self._dir_fd, follow_symlinks=False)
                require(valid_file(initial) and initial.st_size == 0,
                        'owner-only unique regular ledger lock required')
                self._lock_fd = os.open(lock_name, flags, dir_fd=self._dir_fd)
                require(same_inode(initial, os.fstat(self._lock_fd)), 'ledger lock identity changed')
            # Separate file: on macOS SQLite itself needs file locks on the
            # database; flocking the DB inode prevents normal SQLite access.
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self._create:
                self._db_fd = os.open(self.path.name, flags | os.O_CREAT | os.O_EXCL,
                                      0o600, dir_fd=self._dir_fd)
                os.fchmod(self._db_fd, 0o600)
            else:
                initial = os.stat(self.path.name, dir_fd=self._dir_fd, follow_symlinks=False)
                require(valid_file(initial) and 0 < initial.st_size <= MAX_DB_BYTES,
                        'owner-only bounded unique regular ledger file required')
                self._db_fd = os.open(self.path.name, flags, dir_fd=self._dir_fd)
                require(same_inode(initial, os.fstat(self._db_fd)), 'ledger file identity changed')
            self._identity()
            require(sqlite3.sqlite_version_info >= (3, 37, 0),
                    'SQLite STRICT table support required')
            # mode=rw cannot implicitly create a database; creation was O_EXCL.
            self._conn = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True,
                                         isolation_level=None, timeout=0)
            self._identity()
            require(self._conn.execute('PRAGMA journal_mode').fetchone() == ('delete',),
                    'unexpected SQLite journal mode')
            self._conn.execute('PRAGMA synchronous=EXTRA')
            self._conn.execute('PRAGMA recursive_triggers=ON')
            self._conn.execute('PRAGMA trusted_schema=OFF')
            require(self._conn.execute('PRAGMA synchronous').fetchone() == (3,),
                    'SQLite EXTRA durability unavailable')
            if self._create:
                self._initialize()
            self._validate_integrity()
            self._read_state()
            self._identity()
            self._active = True
            return self
        except BaseException as exc:
            self._close()
            if isinstance(exc, Blocked):
                raise
            if isinstance(exc, (OSError, sqlite3.Error, ValueError, TypeError)):
                raise Blocked('cannot establish verified private exclusive ledger') from None
            raise

    def __exit__(self, typ, exc, tb):
        self._close()
        return False

    def _initialize(self):
        # Pre-existing/corrupt files never enter this path. Do not remove a
        # failed creation or retry initialization; the owner must inspect.
        c = self._conn
        require(os.fstat(self._db_fd).st_size == 0, 'new ledger file is not empty')
        c.execute('BEGIN IMMEDIATE')
        try:
            c.execute(f'PRAGMA application_id={APPLICATION_ID}')
            c.execute(f'PRAGMA user_version={VERSION}')
            for _, _, _, sql in SCHEMA:
                c.execute(sql)
            ledger_id = str(uuid4())
            c.execute('INSERT INTO ledger_meta VALUES (1,?,?,0,?)',
                      (VERSION, ledger_id, genesis(ledger_id)))
            c.execute('COMMIT')
        except BaseException:
            if c.in_transaction:
                c.execute('ROLLBACK')
            raise
        # Also persist the new directory entry. SQLite EXTRA includes a
        # directory sync after journal unlink in DELETE mode.
        os.fsync(self._dir_fd)

    def _check_schema(self):
        c = self._conn
        require(c.execute('PRAGMA user_version').fetchone() == (VERSION,)
                and c.execute('PRAGMA application_id').fetchone() == (APPLICATION_ID,),
                'unknown ledger format/version')
        actual = c.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name').fetchall()
        require(actual == EXPECTED_SCHEMA, 'ledger schema differs from exact reviewed version')
        require(c.execute('PRAGMA journal_mode').fetchone() == ('delete',)
                and c.execute('PRAGMA synchronous').fetchone() == (3,)
                and c.execute('PRAGMA recursive_triggers').fetchone() == (1,),
                'ledger SQLite durability settings changed')

    def _validate_integrity(self):
        self._check_schema()
        require(self._conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)],
                'SQLite ledger integrity check failed')

    def _read_state(self):
        self._check_schema()
        c = self._conn
        meta = c.execute('SELECT singleton,version,ledger_id,tail_seq,tail_hash FROM ledger_meta LIMIT 2').fetchall()
        require(len(meta) == 1, 'ledger identity/head missing or ambiguous')
        singleton, version, ledger_id, tail_seq, tail_hash = meta[0]
        require(singleton == 1 and version == VERSION and is_uuid(ledger_id)
                and type(tail_seq) is int and 0 <= tail_seq <= MAX_EVENTS and is_digest(tail_hash),
                'invalid ledger identity/head')
        raw = c.execute('SELECT seq,kind,catalog,stable_key,revision,plan_digest,field_digest,page_id,'
                        'previous_hash,event_hash FROM ledger_event ORDER BY seq LIMIT ?',
                        (MAX_EVENTS + 1,)).fetchall()
        require(len(raw) == tail_seq, 'ledger event sequence/head length mismatch')
        previous = genesis(ledger_id)
        binding = revision = pending = None
        receipts = {}
        page_ids = set()
        counts = dict.fromkeys(CATALOGS, 0)
        for position, event in enumerate(raw, 1):
            seq, kind, catalog, key, rev, plan_digest, field_digest, page_id, prev_hash, h = event
            intent = Intent(catalog, key, rev, plan_digest, field_digest)
            validate_intent(intent)
            require(seq == position and kind in ('intent', 'receipt') and prev_hash == previous
                    and is_digest(h) and h == event_digest(ledger_id, seq, kind, intent, page_id, previous),
                    'ledger hash chain or sequence mismatch')
            previous = h
            if binding is None:
                binding, revision = plan_digest, rev
            require(binding == plan_digest and revision == rev, 'ledger plan/revision binding mismatch')
            ident = (catalog, key)
            if kind == 'intent':
                require(page_id is None and pending is None and ident not in receipts,
                        'duplicate or overlapping ledger intent')
                counts[catalog] += 1
                require(counts[catalog] <= MAX_ROWS[catalog], 'ledger catalog limit exceeded')
                pending = intent
            else:
                require(is_uuid(page_id) and page_id not in page_ids
                        and pending == intent and ident not in receipts,
                        'unmatched or duplicate ledger receipt')
                receipts[ident] = Receipt(intent, page_id)
                page_ids.add(page_id)
                pending = None
        require(previous == tail_hash, 'ledger tail anchor changed or truncated')
        return State(ledger_id, tail_seq, tail_hash, binding, revision, pending, receipts)

    def _assert_active(self):
        require(self._active and not self._poisoned and self._pid == os.getpid(),
                'verified active ledger context required')
        try:
            self._identity()
        except (OSError, Blocked):
            self._poisoned = True
            self._owned_intent = None
            raise Blocked('ledger filesystem identity unverifiable; stop without retry') from None

    def _snapshot(self):
        try:
            self._assert_active()
            c = self._conn
            c.execute('BEGIN')
            try:
                state = self._read_state()
                c.execute('COMMIT')
            except BaseException:
                if c.in_transaction:
                    c.execute('ROLLBACK')
                raise
            self._identity()
            return state
        except (OSError, sqlite3.Error, Blocked, ValueError, TypeError):
            self._poisoned = True
            self._owned_intent = None
            raise Blocked('ledger snapshot unverifiable; stop without retry') from None

    @property
    def private(self):
        if self._active and not self._poisoned:
            self._assert_active()
            return True
        return False

    @property
    def durable(self):
        if self._active and not self._poisoned:
            self._snapshot()
            return True
        return False

    @property
    def exclusive(self):
        if self._active and not self._poisoned:
            self._assert_active()
            return True
        return False

    @property
    def binding(self):
        return self._snapshot().binding

    @property
    def initial_empty_confirmed(self):
        # Synthetic caller attests empty-draft preflight by first write_intent;
        # this ledger cannot independently prove Notion target emptiness.
        return self._snapshot().tail_seq > 0

    @property
    def pending(self):
        return self._snapshot().pending

    @property
    def receipts(self):
        return dict(self._snapshot().receipts)

    def _append(self, kind, intent, page_id):
        validate_intent(intent)
        if kind == 'receipt':
            require(is_uuid(page_id), 'invalid receipt page identity')
        try:
            self._assert_active()
            c = self._conn
            c.execute('BEGIN IMMEDIATE')
            try:
                old = self._read_state()
                require(old.tail_seq < MAX_EVENTS, 'ledger event limit reached')
                ident = (intent.catalog, intent.key)
                if kind == 'intent':
                    require(old.pending is None and ident not in old.receipts,
                            'pending or duplicate intent; owner reconciliation required')
                    require(sum(k[0] == intent.catalog for k in old.receipts)
                            < MAX_ROWS[intent.catalog], 'ledger catalog limit exceeded')
                    require(old.binding in (None, intent.plan_digest)
                            and old.revision in (None, intent.revision),
                            'ledger plan/revision changed')
                else:
                    # A receipt may only finalize an intent committed by this
                    # exact still-active context after caller readback. Opening
                    # a pending intent does not grant receipt authority.
                    require(old.pending == intent and self._owned_intent == intent
                            and ident not in old.receipts
                            and all(r.page_id != page_id for r in old.receipts.values()),
                            'unknown, reopened or duplicate pending receipt')
                seq = old.tail_seq + 1
                h = event_digest(old.ledger_id, seq, kind, intent, page_id, old.tail_hash)
                c.execute('INSERT INTO ledger_event VALUES (?,?,?,?,?,?,?,?,?,?)',
                          (seq, kind, intent.catalog, intent.key, intent.revision, intent.plan_digest,
                           intent.field_digest, page_id, old.tail_hash, h))
                updated = c.execute('UPDATE ledger_meta SET tail_seq=?,tail_hash=? WHERE singleton=1',
                                    (seq, h))
                require(updated.rowcount == 1, 'ledger head update failed')
                proposed = self._read_state()
                require(proposed.tail_seq == seq and proposed.tail_hash == h,
                        'ledger staged readback mismatch')
                c.execute('COMMIT')
            except BaseException as exc:
                if c.in_transaction:
                    c.execute('ROLLBACK')
                raise exc
            self._identity()
            confirmed = self._snapshot()
            require(confirmed == proposed, 'ledger postcommit readback mismatch')
            self._owned_intent = intent if kind == 'intent' else None
        except BaseException as exc:
            # Even if SQLite reports a rolled-back or successful commit, a
            # lost/failed acknowledgment is never retried by this instance.
            self._poisoned = True
            self._owned_intent = None
            if isinstance(exc, (OSError, sqlite3.Error, ValueError, TypeError)):
                raise Blocked('ledger append not safely confirmed; stop without retry') from None
            raise

    def write_intent(self, intent):
        self._append('intent', intent, None)

    def write_receipt(self, receipt):
        require(type(receipt) is Receipt, 'invalid receipt type')
        self._append('receipt', receipt.intent, receipt.page_id)
