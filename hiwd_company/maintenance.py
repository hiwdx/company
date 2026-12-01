"""Operator-only EDGAR validation. No import path from this cache to public serving."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
from getpass import getpass
import hashlib
from http.client import HTTPSConnection
from ipaddress import ip_address
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import sys
from time import monotonic
from urllib.request import HTTPSHandler, ProxyHandler, build_opener

from .catalog import CIK
from .discovery import MAX_LEDGER_DB_BYTES, Research, SourceUnavailable
from .sec import NoRedirect, SECClient
from .sec_storage import APP_GID, APP_UID, DATA_ROOT, LOCK_NAME, shared_budget

TASKS_PER_DAY, REQUESTS_PER_DAY = 3, 16
PUBLIC_WINDOW_REQUESTS = 4
HOSTS = ('www.sec.gov', 'data.sec.gov')
OPERATOR_STOP = 'operator_stop'


class Paused(RuntimeError):
    pass


class Deadline(BaseException):
    pass


class RequestDeadlineExceeded(Exception):
    pass


class TaskRequestLimitExceeded(Exception):
    pass


class Ledger:
    def __init__(self, path, clock=lambda: datetime.now(timezone.utc), *, max_bytes=MAX_LEDGER_DB_BYTES):
        self.path, self.clock, self.max_bytes = Path(path), clock, max_bytes
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS spend (day TEXT PRIMARY KEY, tasks INT DEFAULT 0, requests INT DEFAULT 0);
                CREATE TABLE IF NOT EXISTS filings (cik TEXT PRIMARY KEY, next_at INT);
                CREATE TABLE IF NOT EXISTS control (stop TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS public_active (cik TEXT PRIMARY KEY, started_at INT NOT NULL);
                CREATE TABLE IF NOT EXISTS consumed_public_windows (
                    authorization_id TEXT PRIMARY KEY, release_sha TEXT NOT NULL,
                    cik TEXT NOT NULL, accession TEXT, starts_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL, requests INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS public_operation_tasks (
                    task_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES consumed_public_windows(authorization_id));
                CREATE TABLE IF NOT EXISTS pilot_runs (
                    run_id TEXT PRIMARY KEY, day TEXT NOT NULL, max_requests INT NOT NULL,
                    requests INT NOT NULL DEFAULT 0, state TEXT NOT NULL, cik TEXT,
                    started_at INT NOT NULL, finished_at INT
                );
                CREATE TABLE IF NOT EXISTS pilot_attempts (
                    run_id TEXT NOT NULL, sequence INT NOT NULL, url TEXT NOT NULL,
                    reserved_at INT NOT NULL, finished_at INT, status TEXT NOT NULL,
                    http_status INT NOT NULL DEFAULT 0, mime TEXT NOT NULL DEFAULT '',
                    bytes INT NOT NULL DEFAULT 0, sha256 TEXT, elapsed_ms INT,
                    PRIMARY KEY(run_id, sequence),
                    FOREIGN KEY(run_id) REFERENCES pilot_runs(run_id)
                );
            """)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=2)
        page_size = db.execute('PRAGMA page_size').fetchone()[0]
        db.execute(f'PRAGMA max_page_count={max(1, self.max_bytes // page_size)}')
        with closing(db) as db, db:
            yield db

    def stopped(self):
        with self.connection() as db:
            return db.execute('SELECT stop FROM control').fetchone() is not None

    def halt(self, state):
        with self.connection() as db:
            db.execute('INSERT OR IGNORE INTO control VALUES(?)', (state,))

    @staticmethod
    def stop_reason(db):
        states = {row[0] for row in db.execute('SELECT stop FROM control')}
        if states - {OPERATOR_STOP}:
            return 'upstream_stopped'
        return 'research_operator_stopped' if OPERATOR_STOP in states else None

    def start_pilot(self, run_id, *, max_requests=5):
        """Persist a one-shot run only when its full request allowance fits today's budget."""
        if not run_id or len(run_id) > 80 or not run_id.replace('-', '').replace('_', '').isalnum():
            raise ValueError('invalid_pilot_run_id')
        if not isinstance(max_requests, int) or not 1 <= max_requests <= 5:
            raise ValueError('invalid_pilot_request_limit')
        now = self.clock()
        day = now.astimezone(timezone.utc).date().isoformat()
        stamp = int(now.timestamp())
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM control').fetchone():
                raise Paused('upstream_stopped')
            if db.execute('SELECT 1 FROM pilot_runs WHERE run_id=?', (run_id,)).fetchone():
                raise Paused('pilot_already_started')
            db.execute('INSERT OR IGNORE INTO spend(day) VALUES(?)', (day,))
            tasks, requests = db.execute('SELECT tasks, requests FROM spend WHERE day=?', (day,)).fetchone()
            if tasks >= TASKS_PER_DAY:
                raise Paused('daily_task_budget')
            if requests + max_requests > REQUESTS_PER_DAY:
                raise Paused('pilot_request_budget_insufficient')
            db.execute('INSERT INTO pilot_runs(run_id,day,max_requests,state,started_at) VALUES(?,?,?,?,?)',
                       (run_id, day, max_requests, 'running', stamp))
            db.execute('UPDATE spend SET tasks=tasks+1 WHERE day=?', (day,))

    def set_pilot_issuer(self, run_id, cik):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            changed = db.execute('UPDATE pilot_runs SET cik=? WHERE run_id=? AND state=? AND cik IS NULL',
                                 (cik, run_id, 'running')).rowcount
            if not changed:
                raise Paused('pilot_issuer_already_set_or_stopped')

    def pilot_state(self, run_id):
        with self.connection() as db:
            row = db.execute('SELECT run_id,day,max_requests,requests,state,cik,started_at,finished_at '
                             'FROM pilot_runs WHERE run_id=?', (run_id,)).fetchone()
            if not row:
                return None
            attempts = db.execute('SELECT sequence,url,reserved_at,finished_at,status,http_status,mime,bytes,sha256,elapsed_ms '
                                  'FROM pilot_attempts WHERE run_id=? ORDER BY sequence', (run_id,)).fetchall()
        names = ('run_id','day','max_requests','requests','state','cik','started_at','finished_at')
        attempt_names = ('sequence','url','reserved_at','finished_at','status','http_status','mime','bytes','sha256','elapsed_ms')
        return {**dict(zip(names, row)), 'attempts':[dict(zip(attempt_names, item)) for item in attempts]}

    def finish_pilot(self, run_id, state):
        if state not in ('awaiting_review', 'failed', 'interrupted'):
            raise ValueError('invalid_pilot_state')
        with self.connection() as db:
            db.execute('UPDATE pilot_runs SET state=?,finished_at=? WHERE run_id=? AND state=?',
                       (state, int(self.clock().timestamp()), run_id, 'running'))

    def record_pilot_attempt(self, run_id, sequence, *, status, http_status=0, mime='', size=0,
                             sha256=None, elapsed_ms=None):
        now = int(self.clock().timestamp())
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE pilot_attempts SET finished_at=?,status=?,http_status=?,mime=?,bytes=?,sha256=?,elapsed_ms=? '
                       'WHERE run_id=? AND sequence=? AND status=?',
                       (now, status, http_status, mime, size, sha256, elapsed_ms,
                        run_id, sequence, 'reserved'))
            if status != 'ok':
                db.execute('UPDATE pilot_runs SET state=?,finished_at=? WHERE run_id=? AND state=?',
                           ('failed', now, run_id, 'running'))

    def window_reason(self, window, cik, accession):
        if not window.matches(cik, accession):
            return 'outside_public_research_scope'
        with self.connection() as db:
            return self._window_reason(db, window, self.clock())

    @staticmethod
    def _window_admission(db, window):
        if not db.execute('SELECT 1 FROM public_active WHERE cik=?', (window.cik,)).fetchone():
            return None
        grant = db.execute('SELECT authorization_id, release_sha, cik, accession, starts_at, expires_at, requests '
                           'FROM consumed_public_windows WHERE authorization_id=?',
                           (window.authorization_id,)).fetchone()
        operation = db.execute('SELECT operation_id FROM public_operation_tasks WHERE task_id=?',
                               (window.authorization_id,)).fetchone()
        return grant if (grant and grant[:6] == window.identity()
                         and (operation[0] if operation else None) == window.operation_id) else None

    def window_admitted(self, window):
        with self.connection() as db:
            return (window.active_at(self.clock()) and not self.stop_reason(db)
                    and self._window_admission(db, window) is not None)

    @staticmethod
    def _window_reason(db, window, now):
        if not window.active_at(now):
            return 'public_research_window_closed'
        if db.execute('SELECT 1 FROM consumed_public_windows WHERE authorization_id=?',
                      (window.authorization_id,)).fetchone():
            return 'public_research_task_consumed'
        return Ledger.stop_reason(db)

    def research_reason(self, cik):
        now = self.clock()
        day = now.astimezone(timezone.utc).date().isoformat()
        with self.connection() as db:
            return self.stop_reason(db) or self._admission_reason(db, cik, day, int(now.timestamp()), public=True)

    @staticmethod
    def _admission_reason(db, cik, day, stamp, *, public):
        if public and db.execute('SELECT 1 FROM public_active LIMIT 1').fetchone():
            return 'maintenance_worker_busy'
        spend = db.execute('SELECT tasks,requests FROM spend WHERE day=?', (day,)).fetchone()
        if spend and (spend[0] >= TASKS_PER_DAY or spend[1] >= REQUESTS_PER_DAY):
            return 'daily_task_budget'
        previous = db.execute('SELECT next_at FROM filings WHERE cik=?', (cik,)).fetchone()
        if previous and previous[0] > stamp:
            return 'same_issuer_already_checked_or_cooling_down'
        return None

    def reserve(self, *, cik=None, public=False, pilot_id=None, pilot_limit=5, request_url=None,
                public_window=None, accession=None):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            now = self.clock()
            day = now.astimezone(timezone.utc).date().isoformat()
            stamp = int(now.timestamp())
            if reason := self.stop_reason(db):
                raise Paused(reason)
            if public_window:
                if not public_window.active_at(now):
                    raise Paused('public_research_window_closed')
                if cik is None:
                    grant = self._window_admission(db, public_window)
                    if not grant:
                        raise Paused('public_research_task_not_admitted')
                    if grant[6] >= PUBLIC_WINDOW_REQUESTS:
                        raise Paused('task_request_budget')
                    db.execute('UPDATE consumed_public_windows SET requests=requests+1 WHERE authorization_id=?',
                               (public_window.authorization_id,))
                else:
                    if not public or not public_window.matches(cik, accession):
                        raise Paused('outside_public_research_scope')
                    reason = self._window_reason(db, public_window, now)
                    if reason:
                        raise Paused(reason)
            db.execute('INSERT OR IGNORE INTO spend(day) VALUES(?)', (day,))
            if cik is None:
                requests, = db.execute('SELECT requests FROM spend WHERE day=?', (day,)).fetchone()
                if requests >= REQUESTS_PER_DAY:
                    raise Paused('daily_request_budget')
                if pilot_id:
                    run = db.execute('SELECT requests,max_requests,state FROM pilot_runs WHERE run_id=?',
                                     (pilot_id,)).fetchone()
                    if not run or run[2] != 'running':
                        raise Paused('pilot_not_running')
                    if run[0] >= min(run[1], pilot_limit):
                        raise Paused('pilot_request_budget')
                    if not request_url:
                        raise Paused('pilot_request_budget')
                    sequence = run[0] + 1
                    db.execute('UPDATE pilot_runs SET requests=? WHERE run_id=? AND state=?',
                               (sequence, pilot_id, 'running'))
                    db.execute('INSERT INTO pilot_attempts(run_id,sequence,url,reserved_at,status) VALUES(?,?,?,?,?)',
                               (pilot_id, sequence, request_url, stamp, 'reserved'))
                db.execute('UPDATE spend SET requests=requests+1 WHERE day=?', (day,))
                return sequence if pilot_id else None
            if reason := self._admission_reason(db, cik, day, stamp, public=public):
                raise Paused(reason)
            if pilot_id:
                raise Paused('pilot_task_already_reserved')
            db.execute('UPDATE spend SET tasks=tasks+1 WHERE day=?', (day,))
            db.execute('INSERT OR REPLACE INTO filings VALUES(?,?)', (cik, stamp + 1800))
            if public:
                db.execute('INSERT OR REPLACE INTO public_active VALUES(?,?)', (cik, stamp))
            if public_window:
                db.execute('INSERT INTO consumed_public_windows VALUES(?,?,?,?,?,?,0)', public_window.identity())
                if public_window.operation_id:
                    db.execute('INSERT INTO public_operation_tasks VALUES(?,?)',
                               (public_window.authorization_id, public_window.operation_id))

    def succeeded(self, cik):
        with self.connection() as db:
            db.execute('UPDATE filings SET next_at=? WHERE cik=?', (int(self.clock().timestamp()) + 21600, cik))
            db.execute('DELETE FROM public_active WHERE cik=?', (cik,))

    def failed(self, cik):
        with self.connection() as db:
            db.execute('DELETE FROM public_active WHERE cik=?', (cik,))

    def active(self, cik):
        with self.connection() as db:
            return db.execute('SELECT 1 FROM public_active WHERE cik=?', (cik,)).fetchone() is not None

    def recover_interrupted(self, lock_path, *, keep_cooldown=False):
        try:
            with exclusive(lock_path):
                with self.connection() as db:
                    db.execute('BEGIN IMMEDIATE')
                    ciks = [row[0] for row in db.execute('SELECT cik FROM public_active').fetchall()]
                    db.execute('DELETE FROM public_active')
                    if not keep_cooldown:
                        db.executemany('DELETE FROM filings WHERE cik=?', ((cik,) for cik in ciks))
                return ciks
        except Paused:
            return []


def connect_public(target, timeout, source_address):
    address, port = target
    resolved = socket.getaddrinfo(address, port, type=socket.SOCK_STREAM)
    ips = tuple(dict.fromkeys(ip_address(x[4][0]) for x in resolved))
    if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved or
                      getattr(ip, 'ipv4_mapped', None) or getattr(ip, 'scope_id', None) for ip in ips):
        raise OSError('disallowed DNS response')
    # Pass a numeric address to the connector. The surrounding TLS connection
    # retains the SEC hostname for SNI and hostname verification.
    return socket.create_connection((str(ips[0]), port), timeout, source_address)


class SECTransport(HTTPSHandler):
    def https_open(self, request):
        def connect(host, **kwargs):
            if host not in HOSTS:
                raise ValueError('unapproved SEC destination')
            conn = HTTPSConnection(host, **kwargs)
            conn._create_connection = connect_public
            return conn
        return self.do_open(connect, request, context=self._context)


class BudgetedSEC(SECClient):
    def __init__(self, contact, ledger, *, transport=None, soft_fail=False, clock=monotonic,
                 pilot_id=None, pilot_limit=5, task_request_limit=None, public_window=None):
        self.ledger = ledger
        self.deadline = None
        self.soft_fail = soft_fail
        self.clock = clock
        self.pilot_id = pilot_id
        self.pilot_limit = pilot_limit
        self._reservation = None
        self._requests = 0
        transport = transport or build_opener(ProxyHandler({}), SECTransport(), NoRedirect())

        class ReservedOpener:
            def open(_self, request, timeout):
                remaining = (self.deadline - self.clock()) if self.deadline is not None else None
                if remaining is not None and remaining <= 0:
                    raise RequestDeadlineExceeded
                if task_request_limit is not None and self._requests >= task_request_limit:
                    raise TaskRequestLimitExceeded
                self._reservation = ledger.reserve(pilot_id=self.pilot_id, pilot_limit=self.pilot_limit,
                                                   request_url=request.full_url if self.pilot_id else None,
                                                   public_window=public_window)
                self._requests += 1
                if public_window:
                    if not public_window.active_at(ledger.clock()):
                        raise Paused('public_research_window_closed')
                    with ledger.connection() as db:
                        if reason := ledger.stop_reason(db):
                            raise Paused(reason)
                limit = min(12, timeout, remaining) if remaining is not None else min(12, timeout)
                return transport.open(request, timeout=limit)
        super().__init__(contact, ReservedOpener())

    def set_deadline(self, deadline):
        self.deadline = deadline

    def get(self, url, expected='json'):
        if self.deadline is not None and self.clock() >= self.deadline:
            from .sec import SourceResult
            return SourceResult('task_deadline')
        self._reservation = None
        started = self.clock()
        try:
            result = super().get(url, expected)
            if self.deadline is not None and self.clock() >= self.deadline:
                from .sec import SourceResult
                result = SourceResult('task_deadline', http_status=result.http_status, mime=result.mime)
            if self.pilot_id and self._reservation is not None:
                self.ledger.record_pilot_attempt(
                    self.pilot_id, self._reservation, status=result.status, http_status=result.http_status,
                    mime=result.mime, size=result.response_bytes or len(result.body),
                    sha256=hashlib.sha256(result.body).hexdigest() if result.body else None,
                    elapsed_ms=max(0, int((self.clock() - started) * 1000)))
            return result
        except RequestDeadlineExceeded:
            from .sec import SourceResult
            result = SourceResult('task_deadline')
            self._record_pilot_failure(result, started)
            return result
        except TaskRequestLimitExceeded:
            from .sec import SourceResult
            return SourceResult('task_request_budget')
        except Paused as exc:
            if not self.soft_fail:
                raise
            from .sec import SourceResult
            result = SourceResult(str(exc))
            self._record_pilot_failure(result, started)
            return result
        except sqlite3.Error:
            if not self.soft_fail:
                raise
            from .sec import SourceResult
            result = SourceResult('storage_limit')
            self._record_pilot_failure(result, started)
            return result

    def _record_pilot_failure(self, result, started):
        if self.pilot_id and self._reservation is not None:
            self.ledger.record_pilot_attempt(self.pilot_id, self._reservation, status=result.status,
                                             elapsed_ms=max(0, int((self.clock() - started) * 1000)))

    def record_status(self, status, mime, expected):
        state = super().record_status(status, mime, expected)
        if self.stopped:
            self.ledger.halt(self.stopped)
        return state


@contextmanager
def exclusive(path):
    with path.open('a') as fp:
        try:
            fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Paused('maintenance_worker_busy') from exc
        yield fp


def timeout(_sig, _frame):
    raise Deadline


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_mutually_exclusive_group(required=True)
    command.add_argument('--cik')
    command.add_argument('--stop-public-research', action='store_true')
    command.add_argument('--resume-public-research', metavar='PO_APPROVAL')
    parser.add_argument('--approved-awake-window', action='store_true')
    args = parser.parse_args()
    if args.stop_public_research or args.resume_public_research is not None:
        budget = shared_budget()
        if os.geteuid() != 0 or not DATA_ROOT.is_mount() or not budget.is_file() or budget.is_symlink():
            parser.error('root access on the existing persistent volume is required')
        if args.resume_public_research is not None and not re.fullmatch(r'[A-Za-z0-9/_-]{1,80}', args.resume_public_research):
            parser.error('provide the recorded PO approval reference')
        # The operator may stop a running worker without waiting for its lock.
        # Use the existing schema and file, with no migration or implicit create.
        # Interpret the app-owned SQLite file with app privileges.
        os.setgroups([])
        os.setgid(APP_GID)
        os.setuid(APP_UID)
        with closing(sqlite3.connect(budget.as_uri() + '?mode=rw', uri=True, timeout=2)) as db, db:
            db.execute('PRAGMA trusted_schema=OFF')
            if args.stop_public_research:
                db.execute('INSERT OR IGNORE INTO control VALUES(?)', (OPERATOR_STOP,))
            else:
                db.execute('DELETE FROM control WHERE stop=?', (OPERATOR_STOP,))
            reason = Ledger.stop_reason(db)
        print(reason or 'operator_stop_cleared', args.resume_public_research or '', sep=' ')
        return 0
    if not CIK.fullmatch(args.cik):
        parser.error('invalid CIK')
    if (os.environ.get('HIWD_SEC_MAINTENANCE') != '1' or not args.approved_awake_window
            or not sys.stdin.isatty() or not Path('/data').is_mount()):
        print('maintenance_disabled')
        return 2
    os.umask(0o077)
    directory = DATA_ROOT / 'maintenance'
    budget = shared_budget()
    directory.mkdir(mode=0o700, exist_ok=True)
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(120)
    try:
        with exclusive(budget.with_name(LOCK_NAME)):
            ledger = Ledger(budget)
            if ledger.stopped():
                raise Paused('upstream_stopped')
            user_agent = getpass('Authorized SEC User-Agent: ')
            client = BudgetedSEC(user_agent, ledger)
            ledger.reserve(cik=args.cik)
            os.environ['HIWD_REQUIRE_PARSER_SANDBOX'] = '1'
            research = Research(directory / 'sources.sqlite', client=client)
            try:
                result = research.run(args.cik)
                state = result.get('verification', 'review_required')
                if state in ('financials_verified', 'document_verified'):
                    ledger.succeeded(args.cik)
                print(state)
                return 0 if state in ('financials_verified', 'document_verified') else 2
            finally:
                research.close()
    except Paused as err:
        print(str(err))
        return 2
    except (Deadline, SourceUnavailable, OSError, ValueError, KeyError):
        print('maintenance_failed')
        return 2
    finally:
        signal.alarm(0)


if __name__ == '__main__':
    raise SystemExit(main())
