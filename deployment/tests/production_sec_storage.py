"""Regression fixture invoked inside the production image, with no external network."""
from base64 import b64encode
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import fcntl
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from tempfile import TemporaryDirectory

from hiwd_company.maintenance import Ledger, Paused, exclusive
from hiwd_company.offline_directory import FILENAME
from hiwd_company.sec import DIRECTORY_URL
from hiwd_company.sec_storage import APP_GID, APP_UID, DATA_ROOT, LOCK_NAME, prepare, shared_budget


HOST = 'hiwd-company-alpha.fly.dev'
CIK = '0001018724'
SHA = 'a' * 40
PRIVATE = DATA_ROOT / 'maintenance'
LEGACY = PRIVATE / 'budget.sqlite'
PILOT = PRIVATE / 'adbe-pilot'
EXPECTED = PRIVATE / 'ledger-before-migration.json'


def snapshot_file():
    observed = datetime.now(timezone.utc)
    raw = json.dumps({'fields': ['cik', 'name', 'ticker', 'exchange'],
                      'data': [[1018724, 'AMAZON COM INC', 'AMZN', 'Nasdaq']]}).encode()
    receipt = {'url': DIRECTORY_URL, 'observed_at': observed.isoformat(),
               'server_date': format_datetime(observed, usegmt=True), 'status': 'ok',
               'http_status': 200, 'mime': 'application/json', 'bytes': len(raw),
               'sha256': sha256(raw).hexdigest()}
    snapshot = DATA_ROOT / FILENAME
    snapshot.write_text(json.dumps({'schema': 1, 'receipt': receipt, 'body': b64encode(raw).decode('ascii')}))
    os.chown(snapshot, APP_UID, APP_GID)
    snapshot.chmod(0o600)


def ledger_dump(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        return list(db.iterdump())


def seed():
    os.chown(DATA_ROOT, APP_UID, APP_GID)
    DATA_ROOT.chmod(0o700)
    PRIVATE.mkdir(mode=0o700)
    PILOT.mkdir(mode=0o700)
    (PILOT / 'sources.sqlite').write_text('private fixture bytes')
    (PILOT / 'sources.sqlite').chmod(0o600)
    snapshot_file()
    Ledger(LEGACY)
    LEGACY.chmod(0o644)
    db = sqlite3.connect(LEGACY)
    assert db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
    db.execute('PRAGMA wal_autocheckpoint=0')
    with db:
        db.executemany('INSERT INTO spend VALUES(?,?,?)', [('2026-11-30', 0, 1), ('2026-12-01', 1, 4)])
        db.execute('INSERT INTO control VALUES(?)', ('upstream_429',))
        db.execute('INSERT INTO filings VALUES(?,?)', ('0000796343', 1796154000))
        db.execute('INSERT INTO consumed_public_windows VALUES(?,?,?,?,?,?,?)',
                   ('prior-amzn-window', SHA, CIK, None, 1796150400, 1796154000, 3))
        db.execute('INSERT INTO pilot_runs VALUES(?,?,?,?,?,?,?,?)',
                   ('issue23-adbe-once', '2026-12-01', 5, 4, 'awaiting_review', '0000796343', 1796150400, 1796150500))
        db.execute('INSERT INTO pilot_attempts VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                   ('issue23-adbe-once', 1, DIRECTORY_URL, 1796150400, 1796150401, 'ok', 200,
                    'application/json', 100, SHA, 10))
    EXPECTED.write_text(json.dumps(list(db.iterdump())))
    # Simulate an unclean exit after commit so the migration has to recover WAL.
    assert LEGACY.with_name('budget.sqlite-wal').stat().st_size > 32
    os._exit(0)


def before():
    assert os.geteuid() == APP_UID
    try:
        with LEGACY.open('rb'):
            raise AssertionError('legacy layout failed to reproduce the incident')
    except PermissionError:
        print('Confirmed UID 10001 cannot open the previous ledger path')


def check_mode(path, uid, gid, mode):
    info = path.stat()
    assert (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (uid, gid, mode), path


def after():
    check_mode(DATA_ROOT, 0, APP_GID, 0o1770)
    check_mode(PRIVATE, 0, 0, 0o700)
    check_mode(PILOT, 0, 0, 0o700)
    check_mode(PILOT / 'sources.sqlite', 0, 0, 0o600)
    budget = shared_budget()
    check_mode(budget.parent, 0, APP_GID, 0o1770)
    check_mode(budget, APP_UID, APP_GID, 0o600)
    check_mode(budget.with_name(LOCK_NAME), 0, APP_GID, 0o660)
    assert (PILOT / 'sources.sqlite').read_text() == 'private fixture bytes'
    assert LEGACY.is_symlink() and LEGACY.resolve() == budget
    assert ledger_dump(budget) == ledger_dump(LEGACY) == json.loads(EXPECTED.read_text())
    assert not LEGACY.with_name('budget.sqlite-wal').exists()
    print('Original ledger, pilot data, authorization records and upstream stop preserved')


def request(path, status=200, method='GET', payload=None):
    conn = HTTPConnection('127.0.0.1', 8080, timeout=2)
    try:
        conn.request(method, path, body=payload, headers={
            'Host': HOST, 'Origin': 'https://' + HOST, 'Content-Type': 'application/json',
        })
        response = conn.getresponse()
        assert response.status == status, (path, response.status, status)
        return json.loads(response.read())
    finally:
        conn.close()


def probe():
    assert (os.geteuid(), os.getegid(), os.getgroups()) == (APP_UID, APP_GID, [])
    identity = {key: value.split() for key, value in
                (line.split(':', 1) for line in Path('/proc/1/status').read_text().splitlines())}
    assert identity['Uid'] == [str(APP_UID)] * 4
    assert identity['Gid'] == [str(APP_GID)] * 4
    assert identity['NoNewPrivs'] == ['1']
    assert identity['Groups'] == []
    budget = shared_budget()
    with exclusive(budget.with_name(LOCK_NAME)):
        try:
            with exclusive(budget.with_name(LOCK_NAME)):
                raise AssertionError('shared lock is not exclusive')
        except Paused:
            pass
        with closing(sqlite3.connect(budget, timeout=2)) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO spend VALUES(?,?,?)', ('2099-01-01', 1, 1))
            db.rollback()
    for path in (LEGACY, PILOT / 'sources.sqlite'):
        try:
            with path.open('rb'):
                raise AssertionError(f'UID 10001 can read private state: {path}')
        except PermissionError:
            pass
    for path in (PRIVATE, budget.with_name(LOCK_NAME)):
        try:
            path.rename(path.with_name(path.name + '-renamed'))
            raise AssertionError(f'UID 10001 can move a root-controlled path: {path}')
        except PermissionError:
            pass
    assert request('/healthz') == {'status': 'ready'}
    assert request('/api/reader')['rows']
    assert request('/api/reader?cik=0000796343')['rows']
    hits = request('/api/search?q=AMZN')['candidates']
    assert len(hits) == 1 and hits[0]['cik'] == CIK and not hits[0]['has_reviewed_snapshot']
    path = '/api/research'
    payload = json.dumps({'cik': CIK})
    enabled = os.environ.get('HIWD_PUBLIC_RESEARCH_ENABLED') == '1'
    if enabled:
        blocked = {'status': 'blocked', 'reason': 'upstream_stopped'}
        assert request(path + '?cik=' + CIK) == blocked
        submission = request(path, method='POST', payload=payload)
        assert {key: submission.get(key) for key in blocked} == blocked, submission
        assert submission.get('cached') is None, submission
        assert not hits[0]['research_available']
        if os.environ.get('HIWD_PUBLIC_SEC_RESEARCH_MODE') == 'continuous':
            reports = request('/api/reports?cik=' + CIK)
            assert reports == {'reports': [], 'research_mode': 'continuous', 'research_reason': 'upstream_stopped'}
    else:
        request(path + '?cik=' + CIK, status=404)
        request(path, status=404, method='POST', payload=payload)
    print(f'Production UID, private data isolation and HTTP verified (research={int(enabled)})')


def expect_refusal(root, error):
    try:
        prepare(root)
    except (RuntimeError, OSError) as exc:
        assert error in str(exc), exc
    else:
        raise AssertionError('unsafe migration was accepted')


def failures():
    with TemporaryDirectory(dir=DATA_ROOT) as temporary:
        root = Path(temporary)
        private = root / 'maintenance'
        private.mkdir()
        legacy = private / 'budget.sqlite'
        Ledger(legacy).halt('prior_stop')
        before_dump = ledger_dump(legacy)
        with (private / 'worker.lock').open('a') as old_worker:
            fcntl.flock(old_worker, fcntl.LOCK_EX)
            expect_refusal(root, 'Resource temporarily unavailable')
        assert ledger_dump(legacy) == before_dump
        budget = shared_budget(root)
        Ledger(budget).halt('second_ledger')
        second_dump = ledger_dump(budget)
        expect_refusal(root, 'Multiple SEC ledgers')
        assert ledger_dump(legacy) == before_dump and ledger_dump(budget) == second_dump
        budget.unlink()
        prepare(root)
        # Simulate interruption after the atomic rename, before the alias was
        # installed, then simulate loss of the shared database after migration.
        legacy.unlink()
        prepare(root)
        assert ledger_dump(budget) == before_dump
        budget.unlink()
        expect_refusal(root, 'Invalid SEC ledger migration pointer')
        assert not budget.exists() and legacy.is_symlink()
        legacy.unlink()
        (private / 'adbe-pilot').mkdir()
        expect_refusal(root, 'history exists without its budget ledger')
        assert not budget.exists()
    print('Active old worker, conflicting ledgers and missing migrated data fail closed')


def operator_stop():
    with closing(sqlite3.connect(shared_budget())) as db:
        assert set(db.execute('SELECT stop FROM control')) == {('upstream_429',), ('operator_stop',)}
    print('Root operator stop persisted across a production-image restart')


if __name__ == '__main__':
    {'seed': seed, 'before': before, 'after': after, 'probe': probe, 'failures': failures,
     'operator-stop': operator_stop}[sys.argv[1]]()
