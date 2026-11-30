"""Operator-only EDGAR validation. No import path from this cache to public serving."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
from getpass import getpass
from http.client import HTTPSConnection
from ipaddress import ip_address
import os
from pathlib import Path
import signal
import socket
import sqlite3
import sys
from time import monotonic
from urllib.request import HTTPSHandler, ProxyHandler, build_opener

from .catalog import CIK
from .discovery import MAX_LEDGER_DB_BYTES, Research, SourceUnavailable
from .sec import NoRedirect, SECClient

TASKS_PER_DAY, REQUESTS_PER_DAY = 3, 16
HOSTS = ('www.sec.gov', 'data.sec.gov')


class Paused(RuntimeError):
    pass


class Deadline(BaseException):
    pass


class RequestDeadlineExceeded(Exception):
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

    def reserve(self, *, cik=None, public=False):
        now = self.clock()
        day = now.astimezone(timezone.utc).date().isoformat()
        stamp = int(now.timestamp())
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM control').fetchone():
                raise Paused('upstream_stopped')
            db.execute('INSERT OR IGNORE INTO spend(day) VALUES(?)', (day,))
            tasks, requests = db.execute('SELECT tasks, requests FROM spend WHERE day=?', (day,)).fetchone()
            if cik is None:
                if requests >= REQUESTS_PER_DAY:
                    raise Paused('daily_request_budget')
                db.execute('UPDATE spend SET requests=requests+1 WHERE day=?', (day,))
                return
            if public:
                active = db.execute('SELECT cik FROM public_active LIMIT 1').fetchone()
                if active:
                    raise Paused('maintenance_worker_busy')
            previous = db.execute('SELECT next_at FROM filings WHERE cik=?', (cik,)).fetchone()
            if previous and previous[0] > stamp:
                raise Paused('same_issuer_already_checked_or_cooling_down')
            if tasks >= TASKS_PER_DAY or requests >= REQUESTS_PER_DAY:
                raise Paused('daily_task_budget')
            db.execute('UPDATE spend SET tasks=tasks+1 WHERE day=?', (day,))
            db.execute('INSERT OR REPLACE INTO filings VALUES(?,?)', (cik, stamp + 1800))
            if public:
                db.execute('INSERT OR REPLACE INTO public_active VALUES(?,?)', (cik, stamp))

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

    def recover_interrupted(self, lock_path):
        try:
            with exclusive(lock_path):
                with self.connection() as db:
                    db.execute('BEGIN IMMEDIATE')
                    ciks = [row[0] for row in db.execute('SELECT cik FROM public_active').fetchall()]
                    db.execute('DELETE FROM public_active')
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
    def __init__(self, contact, ledger, *, transport=None, soft_fail=False, clock=monotonic):
        self.ledger = ledger
        self.deadline = None
        self.soft_fail = soft_fail
        self.clock = clock
        transport = transport or build_opener(ProxyHandler({}), SECTransport(), NoRedirect())

        class ReservedOpener:
            def open(_self, request, timeout):
                remaining = (self.deadline - self.clock()) if self.deadline is not None else None
                if remaining is not None and remaining <= 0:
                    raise RequestDeadlineExceeded
                ledger.reserve()
                limit = min(12, timeout, remaining) if remaining is not None else min(12, timeout)
                return transport.open(request, timeout=limit)
        super().__init__(contact, ReservedOpener())

    def set_deadline(self, deadline):
        self.deadline = deadline

    def get(self, url, expected='json'):
        if self.deadline is not None and self.clock() >= self.deadline:
            from .sec import SourceResult
            return SourceResult('task_deadline')
        try:
            result = super().get(url, expected)
            if self.deadline is not None and self.clock() >= self.deadline:
                from .sec import SourceResult
                return SourceResult('task_deadline')
            return result
        except RequestDeadlineExceeded:
            from .sec import SourceResult
            return SourceResult('task_deadline')
        except Paused as exc:
            if not self.soft_fail:
                raise
            from .sec import SourceResult
            return SourceResult(str(exc))
        except sqlite3.Error:
            if not self.soft_fail:
                raise
            from .sec import SourceResult
            return SourceResult('storage_limit')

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
        yield


def timeout(_sig, _frame):
    raise Deadline


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cik', required=True)
    parser.add_argument('--approved-awake-window', action='store_true')
    args = parser.parse_args()
    if not CIK.fullmatch(args.cik):
        parser.error('invalid CIK')
    if (os.environ.get('HIWD_SEC_MAINTENANCE') != '1' or not args.approved_awake_window
            or not sys.stdin.isatty() or not Path('/data').is_mount()):
        print('maintenance_disabled')
        return 2
    os.umask(0o077)
    directory = Path('/data/maintenance')
    directory.mkdir(mode=0o700, exist_ok=True)
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(120)
    try:
        with exclusive(directory / 'worker.lock'):
            ledger = Ledger(directory / 'budget.sqlite')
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
