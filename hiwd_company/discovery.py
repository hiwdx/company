"""On-demand SEC directory, filings and bounded local cache."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from threading import Lock
from zoneinfo import ZoneInfo

from .catalog import CIK, normalize
from .domain import EvidenceError
from .filings import announcement_window, collect_window, inspect_manifest, iso, periodic_filings
from .parse_worker import parse_in_worker
from .sec import DIRECTORY_URL, SECClient, SourceResult
from .store import Store, public_research_evidence


DATA = 'https://data.sec.gov'
HISTORY_DAYS = 1100
MAX_ARCHIVE_PAGES = 4
MAX_CACHE_BYTES = 96 * 1024 * 1024
MAX_SOURCE_DB_BYTES = 128 * 1024 * 1024
MAX_REPORT_DB_BYTES = 512 * 1024 * 1024
MAX_LEDGER_DB_BYTES = 8 * 1024 * 1024
FAILURE_BACKOFF = timedelta(minutes=2)
MAX_RESULTS = 12
ANNUAL_TARGET = 3
INTERIM_TARGET = 4
RESULT_TTL = timedelta(hours=6)
DIRECTORY_TTL = timedelta(days=1)
ORIGINAL_TTL = timedelta(days=7)
ET = ZoneInfo('America/New_York')


def history_targets_satisfied(rows, next_page_last, cutoff):
    rows = [row for row in rows if iso(row['filingDate']) <= cutoff]
    annual = sorted({row['reportDate'] for row in rows if row['form'] in ('10-K', '20-F', '40-F')}, reverse=True)
    interim = sorted({row['reportDate'] for row in rows if row['form'] == '10-Q'}, reverse=True)
    if len(annual) < ANNUAL_TARGET or len(interim) < INTERIM_TARGET:
        return False
    # A report ends on or before filing. Pages sharing a boundary date must
    # still be examined; the 90-day announcement window must also be covered.
    boundary = min(iso(annual[ANNUAL_TARGET - 1]), iso(interim[INTERIM_TARGET - 1]),
                   cutoff - timedelta(days=89))
    return next_page_last < boundary


def reconcile_coverage(plan, history, readable, attempt=None):
    """Derive each target's state from the currently readable approved versions."""
    plan = dict(plan or {})
    target = set(plan.get('target_accessions', []))
    candidates = [row for row in history if row.get('accession') in target]
    known = {row['accession']: row for row in readable}
    attempt = attempt or {}
    states = {}
    for row in candidates:
        acc, form = row['accession'], row['form']
        exact = known.get(acc)
        if exact and exact['status'] == 'financials_verified':
            state = 'financials_verified'
        elif exact and exact['status'] == 'document_verified':
            state = 'document_verified'
        elif exact:
            state = 'needs_semantic_review'
        elif any(other['accession'] != acc and other.get('report_end') == row['report_end']
                 and other.get('form', '').removesuffix('/A') == form.removesuffix('/A')
                 for other in readable):
            state = 'revision_pending'
        elif form not in ('10-K', '10-Q'):
            state = 'unsupported'
        elif attempt.get('requested_accession') == acc and attempt.get('reason') == 'source_version_requires_review':
            state = 'revision_pending'
        elif attempt.get('requested_accession') == acc and attempt.get('status') in (
                'blocked', 'retryable_failure', 'rejected', 'storage_limit'):
            state = 'failed'
        else:
            state = 'pending'
        states[acc] = state
    for state, key in (('financials_verified', 'verified_accessions'), ('document_verified', 'document_only_accessions'),
                       ('pending', 'pending_accessions'), ('unsupported', 'unsupported_accessions'),
                       ('failed', 'failed_accessions'), ('revision_pending', 'review_pending_accessions'),
                       ('needs_semantic_review', 'semantic_review_accessions')):
        plan[key] = [acc for acc, value in states.items() if value == state]
    plan['financials_verified_count'] = len(plan['verified_accessions'])
    plan['document_only_count'] = len(plan['document_only_accessions'])
    plan['pending_count'] = len(plan['pending_accessions'])
    plan['target_statuses'] = states
    return plan


class SourceUnavailable(ValueError):
    pass


def now():
    return datetime.now(timezone.utc)


def observed_cutoff(record):
    stamp = datetime.fromisoformat(record['observed_at'])
    if stamp.tzinfo is None:
        raise ValueError('missing_observation_timezone')
    if record.get('server_date'):
        server = parsedate_to_datetime(record['server_date'])
        if server.tzinfo is None:
            raise ValueError('malformed_http_date')
        if server - stamp > timedelta(minutes=15):
            raise ValueError('source_clock_ahead')
        stamp = min(server, stamp)
    return stamp.astimezone(ET).date()


def directory(payload):
    names, entries = payload['fields'], payload['data']
    required = {'cik', 'name', 'ticker', 'exchange'}
    if not isinstance(names, list) or len(names) != len(set(names)) or set(names) != required or not isinstance(entries, list):
        raise ValueError('invalid_sec_directory')
    issuers = {}
    for values in entries:
        if not isinstance(values, list) or len(values) != len(names):
            raise ValueError('invalid_sec_directory_row')
        row = dict(zip(names, values))
        cik = str(row['cik']).zfill(10)
        name, ticker, exchange = row['name'], row['ticker'], row['exchange']
        if (not CIK.fullmatch(cik) or not isinstance(name, str) or not name or len(name) > 300
                or not isinstance(ticker, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.\-]{0,23}', ticker)):
            raise ValueError('invalid_sec_directory_identity')
        if not isinstance(exchange, str) or not exchange:
            continue
        item = issuers.setdefault(cik, {'cik': cik, 'name': name, 'label': name, 'securities': []})
        if item['name'] != name:
            raise ValueError('directory_conflicting_issuer_name')
        security = {'ticker': ticker, 'exchange': exchange, 'type': 'SEC 挂牌证券'}
        if security not in item['securities']:
            item['securities'].append(security)
    if not issuers:
        raise ValueError('empty_sec_directory')
    return issuers


def query_directory(catalog, query):
    term = normalize(query)
    if not term:
        return []
    results = []
    for issuer in catalog.values():
        names = normalize(issuer['name'])
        matches = [s['ticker'] for s in issuer['securities'] if normalize(s['ticker']) == term]
        if matches or term == names or (len(term) >= 2 and all(word in names for word in term.split())):
            rank = 0 if matches else 1 if term == names else 2 if names.startswith(term) else 3
            results.append((rank, issuer['name'], issuer['cik'], {**issuer, 'matched_tickers': matches}))
    return [match for _, _, _, match in sorted(results)[:MAX_RESULTS]]


class Cache:
    def __init__(self, path, *, max_db_bytes=MAX_SOURCE_DB_BYTES, max_cache_bytes=MAX_CACHE_BYTES,
                 clock=now):
        self.path = Path(path)
        self.max_db_bytes = max_db_bytes
        self.max_cache_bytes = max_cache_bytes
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS source_cache (
                    url TEXT PRIMARY KEY, observed_at TEXT NOT NULL, body BLOB NOT NULL, receipt TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS research (
                    cik TEXT PRIMARY KEY, observed_at TEXT NOT NULL, result TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS source_failures (
                    url TEXT PRIMARY KEY, retry_at TEXT NOT NULL, status TEXT NOT NULL);
            ''')

    def connect(self):
        db = sqlite3.connect(self.path, timeout=2)
        page_size = db.execute('PRAGMA page_size').fetchone()[0]
        db.execute(f'PRAGMA max_page_count={max(1, self.max_db_bytes // page_size)}')
        return db

    def raw(self, url):
        with closing(self.connect()) as db, db:
            row = db.execute('SELECT body, receipt FROM source_cache WHERE url=?', (url,)).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def remember(self, body, receipt):
        if len(body) > self.max_cache_bytes:
            return False
        encoded = json.dumps(receipt)
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT length(body) FROM source_cache WHERE url=?', (receipt['url'],)).fetchone()
            size = db.execute('SELECT COALESCE(SUM(length(body)),0) FROM source_cache').fetchone()[0]
            needed = max(0, size - (previous[0] if previous else 0) + len(body) - self.max_cache_bytes)
            if needed:
                victims = db.execute('SELECT url,length(body) FROM source_cache WHERE url<>? ORDER BY observed_at',
                                     (receipt['url'],)).fetchall()
                for url, nbytes in victims:
                    db.execute('DELETE FROM source_cache WHERE url=?', (url,))
                    needed -= nbytes
                    if needed <= 0:
                        break
            db.execute('INSERT OR REPLACE INTO source_cache VALUES (?,?,?,?)',
                       (receipt['url'], receipt['observed_at'], body, encoded))
            db.execute('DELETE FROM source_failures WHERE url=?', (receipt['url'],))
        return True

    def reject_cached_page(self, url, body_sha, reason):
        """Quarantine only the exact invalid response; retain failure/backoff evidence."""
        retry_at = (self.clock() + FAILURE_BACKOFF).isoformat()
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT body FROM source_cache WHERE url=?', (url,)).fetchone()
            if row and hashlib.sha256(row[0]).hexdigest() != body_sha:
                return  # A newer response replaced this one; do not poison it.
            if row:
                db.execute('DELETE FROM source_cache WHERE url=?', (url,))
            db.execute('''INSERT INTO source_failures VALUES (?,?,?)
                          ON CONFLICT(url) DO UPDATE SET retry_at=excluded.retry_at, status=excluded.status
                          WHERE excluded.retry_at > source_failures.retry_at''',
                       (url, retry_at, 'invalid_history_page:' + reason[:100]))

    def failure(self, url):
        with closing(self.connect()) as db, db:
            row = db.execute('SELECT retry_at,status FROM source_failures WHERE url=?', (url,)).fetchone()
        if not row:
            return None
        if self.clock() >= datetime.fromisoformat(row[0]):
            with closing(self.connect()) as db, db:
                db.execute('DELETE FROM source_failures WHERE url=?', (url,))
            return None
        return {'retry_at': row[0], 'status': row[1]}

    def mark_failure(self, url, status, *, delay=FAILURE_BACKOFF):
        retry_at = (self.clock() + delay).isoformat()
        try:
            with closing(self.connect()) as db, db:
                db.execute('INSERT OR REPLACE INTO source_failures VALUES (?,?,?)',
                           (url, retry_at, status))
        except sqlite3.Error:
            return False
        return True

    def storage_bytes(self):
        return sum(Path(str(self.path) + suffix).stat().st_size
                   for suffix in ('', '-wal', '-shm', '-journal') if Path(str(self.path) + suffix).exists())

    def report(self, cik):
        with closing(self.connect()) as db, db:
            row = db.execute('SELECT result FROM research WHERE cik=?', (cik,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_report(self, cik, result):
        with closing(self.connect()) as db, db:
            db.execute('INSERT OR REPLACE INTO research VALUES(?,?,?)',
                       (cik, result['observed_at'], json.dumps(result, ensure_ascii=False)))


class Source:
    def __init__(self, cache, client=None, clock=now):
        self.cache, self.client, self.clock = cache, client, clock
        self.lock = Lock()
        self.attempts = []

    def fetch(self, url, kind='json', *, ttl=RESULT_TTL, stale=False):
        with self.lock:
            saved = self.cache.raw(url)
            if saved and self.clock() - datetime.fromisoformat(saved[1]['observed_at']) < ttl:
                body, receipt = saved
                return body, {**receipt, 'cache': 'fresh'}
            failed = self.cache.failure(url)
            if failed:
                if saved and stale:
                    return saved[0], {**saved[1], 'cache': 'stale', 'refresh_status': failed['status']}
                raise SourceUnavailable(failed['status'])
            if self.client:
                received = self.client.get(url, kind)
            else:
                received = SourceResult('network_disabled')
            receipt = {'url': url, 'observed_at': self.clock().isoformat(), 'server_date': received.server_date,
                       'status': received.status, 'http_status': received.http_status, 'mime': received.mime,
                       'bytes': len(received.body), 'sha256': hashlib.sha256(received.body).hexdigest() if received.body else None}
            if len(self.attempts) >= 128:
                self.attempts.pop(0)
            self.attempts.append(receipt)
            if received.status == 'ok':
                try:
                    cached = self.cache.remember(received.body, receipt)
                except sqlite3.Error:
                    cached = False
                return received.body, {**receipt, 'cache': 'live' if cached else 'live_uncached'}
            delay = timedelta(days=1) if received.status in ('authorization_blocked', 'rate_limited') else FAILURE_BACKOFF
            self.cache.mark_failure(url, received.status, delay=delay)
            if saved and stale:
                return saved[0], {**saved[1], 'cache': 'stale', 'refresh_status': received.status}
            raise SourceUnavailable(received.status)


class Research:
    def __init__(self, db, *, user_agent=None, client=None, clock=now, cache_db_bytes=MAX_SOURCE_DB_BYTES,
                 report_db_bytes=None, directory_snapshot=None, public_window=None, public_guard=None):
        self.cache = Cache(db, max_db_bytes=cache_db_bytes, clock=clock)
        self.store = Store(str(db) + '.reports.sqlite', max_bytes=report_db_bytes)
        self.source = Source(self.cache, client or (SECClient(user_agent) if user_agent else None), clock)
        self.clock = clock
        self.lock = Lock()
        self.tasks = {}
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='sec-demand')
        self._catalog = None
        self.directory_snapshot = directory_snapshot
        self.public_window = public_window
        self.public_guard = public_guard
        # The public release seed is a separately rebuilt, hash-pinned store.
        # It is overlaid at read time so a release rollback cannot leak rows
        # from a previous seed into the durable on-demand report database.
        self.seed_store = None

    def stored_reports(self, cik):
        """Merge durable research rows with the active release's verified seed."""
        dynamic = ([Store.report_record(data) for data in self.store.public_reports(cik)]
                   if self.public_window else self.store.reports(cik))
        if self.seed_store is None:
            return dynamic
        by_accession = {row['accession']: row for row in dynamic}
        for row in self.seed_store.reports(cik):
            # The active release artifact is the approved public version for
            # an accession and wins over a possibly older cached copy.
            by_accession[row['accession']] = row
        return sorted(by_accession.values(), key=lambda row: (row.get('report_end', ''),
                                                               row.get('published_on', '')), reverse=True)

    def stored_report(self, cik, accession):
        """Read a verified version from research storage or the active release seed."""
        if self.public_window:
            dynamic = next((data for data in self.store.public_reports(cik)
                            if data['document']['accession'] == accession), None)
        else:
            dynamic = self.store.read(cik, accession)
        seed = self.seed_store.read(cik, accession) if self.seed_store is not None else None
        return seed or dynamic

    def close(self):
        self.pool.shutdown(wait=True)

    def catalog(self):
        if self.directory_snapshot is not None:
            return self.directory_snapshot.catalogue, self.directory_snapshot.source_receipt()
        raw, receipt = self.source.fetch(DIRECTORY_URL, ttl=DIRECTORY_TTL, stale=True)
        if not self._catalog or self._catalog[0] != receipt['sha256']:
            self._catalog = (receipt['sha256'], directory(json.loads(raw)))
        return self._catalog[1], receipt

    def search(self, query):
        catalog, receipt = self.catalog()
        matches = query_directory(catalog, query)
        return {'status': 'ok' if matches else 'not_found', 'scope': 'sec_directory',
                'candidates': matches, 'directory': {'date': observed_cutoff(receipt).isoformat(),
                                                      'cache': receipt['cache'],
                                                      'refresh_status': receipt.get('refresh_status')}}

    def status(self, cik):
        saved = self.cache.report(cik)
        with self.lock:
            task = self.tasks.get(cik)
        if task and not task.done():
            return {'status': 'pending', 'cached': saved}
        if task and task.done():
            try:
                saved = task.result()
            except SourceUnavailable as exc:
                return {'status': 'failed', 'reason': str(exc), 'cached': saved}
            except sqlite3.Error:
                return {'status': 'failed', 'reason': 'storage_limit', 'cached': saved}
            except (ValueError, KeyError, TypeError, AttributeError):
                return {'status': 'failed', 'reason': 'source_validation_failed', 'cached': saved}
        if saved and self.clock() - datetime.fromisoformat(saved['observed_at']) >= RESULT_TTL:
            return {**saved, 'status': 'stale', 'freshness': 'stale'}
        return saved or {'status': 'not_requested'}

    def submit(self, cik, accession=None):
        if not CIK.fullmatch(cik):
            raise ValueError('invalid_cik')
        saved = self.cache.report(cik)
        with self.lock:
            current = self.tasks.get(cik)
            if current is not None and not current.done():
                return {'status': 'pending'}
            if saved and self.is_fresh(saved):
                target = accession or saved['latest_accession']
                report = saved.get('report', {})
                if (report.get('requested_accession') == target
                        and report.get('status') in ('verified', 'document_only', 'unsupported', 'revision_pending', 'no_filing')
                        and self.clock() - datetime.fromisoformat(report['checked_at']) < RESULT_TTL):
                    return saved
            # One issuer at a time avoids a burst or an unbounded queue.
            if any(not task.done() for task in self.tasks.values()):
                return {'status': 'busy'}
            self.tasks.clear()
            self.tasks[cik] = self.pool.submit(self.run, cik, accession)
        return {'status': 'pending'}

    def is_fresh(self, result):
        return (result.get('status') == 'complete'
                and self.clock() - datetime.fromisoformat(result['observed_at']) < RESULT_TTL)

    def run(self, cik, accession=None, *, max_history_pages=MAX_ARCHIVE_PAGES, fail_on_incomplete_history=False):
        if not isinstance(max_history_pages, int) or not 0 <= max_history_pages <= MAX_ARCHIVE_PAGES:
            raise ValueError('invalid_history_page_limit')
        catalog, directory_receipt = self.catalog()
        if cik not in catalog:
            raise EvidenceError('issuer_not_in_official_directory')
        listed = catalog[cik]
        raw, index_receipt = self.source.fetch(f'{DATA}/submissions/CIK{cik}.json', stale=True)
        operating = self.public_window and self.public_window.operation_id
        if operating and index_receipt['cache'] == 'stale':
            raise SourceUnavailable(index_receipt.get('refresh_status') or 'submissions_stale')
        index = json.loads(raw)
        if str(index.get('cik', '')).zfill(10) != cik:
            raise EvidenceError('submission_subject_mismatch')
        if not ({row['ticker'] for row in listed['securities']} & set(index.get('tickers', []))):
            raise EvidenceError('directory_and_submissions_security_mismatch')
        issuer = {**listed, 'name': index['name'], 'label': index['name'], 'sic': index.get('sic'),
                  'industry': index.get('sicDescription')}
        cutoff = observed_cutoff(index_receipt)
        recent_rows, manifest = inspect_manifest(index, cik)
        oldest = min([iso(row['filingDate']) for row in recent_rows] + [entry[0] for entry in manifest.values()])
        requested = 0
        page_digests = {}

        def read_history(name):
            nonlocal requested
            url = f'{DATA}/submissions/{name}'
            cached = self.cache.raw(url)
            fresh = cached and self.clock() - datetime.fromisoformat(cached[1]['observed_at']) < ORIGINAL_TTL
            if not fresh:
                if requested >= max_history_pages:
                    return None
                requested += 1
            try:
                body, receipt = self.source.fetch(url, ttl=ORIGINAL_TTL)
                page_digests[name] = hashlib.sha256(body).hexdigest()
                try:
                    return json.loads(body)
                except (ValueError, UnicodeDecodeError):
                    return {}
            except SourceUnavailable:
                if operating:
                    raise
                return None

        def reject_history(name, reason):
            self.cache.reject_cached_page(f'{DATA}/submissions/{name}', page_digests[name], reason)

        window = collect_window(index, cik, cutoff.isoformat(), oldest.isoformat(), read_history,
                                enough=(lambda rows, last: history_targets_satisfied(rows, last, cutoff))
                                if operating else None, reject_page=reject_history)
        if fail_on_incomplete_history and (window['missing_pages'] or window['rejected_pages']):
            raise EvidenceError('pilot_history_incomplete')
        historical, rows = periodic_filings(window, cik)
        listed_latest = historical[0] if historical else None
        selected_default = listed_latest
        if listed_latest and listed_latest['is_amendment']:
            active = next((item for item in self.stored_reports(cik)
                           if item['accession'] == listed_latest['accession'] and item['status'] == 'financials_verified'), None)
            if not active and listed_latest.get('base_accession'):
                selected_default = next(item for item in historical if item['accession'] == listed_latest['base_accession'])
        if operating and (not selected_default or selected_default['is_amendment']
                          or selected_default['form'] not in ('10-K', '10-Q')):
            selected_default = next((row for row in historical if row['form'] in ('10-K', '10-Q')), None)
        result = {'status': 'complete', 'issuer': issuer, 'observed_at': index_receipt['observed_at'],
                  'source_cutoff': cutoff.isoformat(), 'history': historical, 'directory_date': observed_cutoff(directory_receipt).isoformat(),
                  'history_window': {key: value for key, value in window.items() if key != 'rows'},
                  'announcements': announcement_window(window, cik), 'freshness': index_receipt['cache'],
                  'fetched_accessions': [],
                  'latest_accession': selected_default['accession'] if selected_default else None,
                  'listed_latest_accession': listed_latest['accession'] if listed_latest else None,
                  'directory_status': ('stale' if index_receipt['cache'] == 'stale' else
                                       'observed' if window['complete'] else 'partial'),
                  'verification': 'no_periodic_filing_in_window',
                  'index_refresh_status': index_receipt.get('refresh_status'),
                  'receipts': {'directory': directory_receipt, 'submissions': index_receipt}}
        existing = self.stored_reports(cik)
        verified_accessions = {row['accession'] for row in existing
                               if row['status'] in ('financials_verified', 'document_verified')}
        annual = [row for row in historical if row['form'].removesuffix('/A') in ('10-K', '20-F', '40-F')
                  and not row['is_amendment']]
        interim = [row for row in historical if row['form'].removesuffix('/A') == '10-Q'
                   and not row['is_amendment']]
        foreign_interim = [row for row in window['rows'] if row['form'].removesuffix('/A') == '6-K']
        def distinct_periods(records):
            seen, unique = set(), []
            for row in records:
                if row['report_end'] not in seen:
                    seen.add(row['report_end'])
                    unique.append(row)
            return unique
        annual, interim = distinct_periods(annual), distinct_periods(interim)
        target_rows = annual[:ANNUAL_TARGET] + interim[:INTERIM_TARGET]
        plan_accessions = [row['accession'] for row in target_rows]
        acquisition_plan = {
            'window_days': None,
            'annual_target': ANNUAL_TARGET,
            'interim_target': INTERIM_TARGET,
            'target_accessions': plan_accessions,
            'coverage_state': 'incomplete' if window['missing_pages'] else ('sufficient' if window['unsearched_pages'] else 'exhausted'),
            'annual_found': min(len(annual), ANNUAL_TARGET),
            'interim_found': min(len(interim), INTERIM_TARGET),
            'interim_classification': ('unsupported' if foreign_interim and not interim else '10-Q'),
            'unsupported_accessions': [row['accession'] for row in target_rows if row['form'] not in ('10-K', '10-Q')],
            'amendment_accessions': [row['accession'] for row in historical if row['is_amendment']],
            'verified_accessions': [key for key in plan_accessions if key in verified_accessions],
            'pending_accessions': [row['accession'] for row in target_rows
                                   if row['form'] in ('10-K', '10-Q') and row['accession'] not in verified_accessions],
            'foreign_20f_accessions': [row['accession'] for row in annual
                                       if row['form'].removesuffix('/A') == '20-F'],
            'foreign_6k_review_candidates': [row['accessionNumber'] for row in foreign_interim],
            'foreign_interim_classification': '6-K are not counted as interim reports until official filing content confirms that role',
            'fetch_policy': 'one selected filing per request; verified accessions are read from the shared store',
            'current_numeric_extraction_forms': ['10-K', '10-Q'],
            'foreign_numeric_extraction': 'not enabled; preserve official source navigation pending a reviewed 20-F and actual interim 6-K adapter',
        }
        result['acquisition_plan'] = acquisition_plan
        if index_receipt['cache'] == 'stale':
            result['status'] = 'stale'
        target = accession or result['latest_accession']
        checked_at = self.clock().isoformat()
        result['report'] = {'requested_accession': target, 'checked_at': checked_at, 'status': 'no_filing'}
        if operating and not target and historical:
            result['verification'] = 'unsupported_filing_form'
            result['report']['status'] = 'unsupported'
        chosen = next((row for row in rows if row['accessionNumber'] == target), None)
        if accession and chosen is None:
            raise EvidenceError('filing_not_found_in_official_window')
        if operating and accession and accession not in plan_accessions:
            raise EvidenceError('filing_outside_public_history')
        if chosen:
            record = next(row for row in historical if row['accession'] == chosen['accessionNumber'])
            if not window['complete'] and not accession and chosen['filingDate'] < window['recent_from']:
                result['verification'] = 'partial_history_latest_unproven'
                result['report']['status'] = 'partial_history'
            elif record['form'].removesuffix('/A') not in ('10-K', '10-Q'):
                result['verification'] = 'unsupported_filing_form'
                result['report']['status'] = 'unsupported'
            else:
                self.materialize(issuer, chosen, record, result, existing)
        durable = [r for r in self.stored_reports(cik) if r['status'] in ('financials_verified', 'document_verified')]
        result['fetched_accessions'] = [r['accession'] for r in durable]
        result['acquisition_plan'] = reconcile_coverage(acquisition_plan, historical, self.stored_reports(cik), result['report'])
        result['report']['last_verified'] = next((item for item in durable if item['status'] == 'financials_verified'), None)
        try:
            self.cache.save_report(cik, result)
        except sqlite3.Error:
            # The verified report store is authoritative; summary cache failure
            # must not hide a report already committed there.
            result['summary_cache_status'] = 'storage_limit'
        return result

    def materialize(self, issuer, chosen, record, result, existing):
        cik, url = issuer['cik'], record['original_url']
        result['selected_accession'] = record['accession']
        attempt = result['report']
        try:
            active = next((item for item in existing if item['accession'] == record['accession']
                           and item['status'] in ('financials_verified', 'document_verified')), None)
            if active:
                stored = self.stored_report(cik, record['accession'])
                if (not stored or stored['document']['original_url'] != url
                        or stored['document']['report_end'] != record['report_end']
                        or stored['document']['form'] != record['form']):
                    raise EvidenceError('source_version_requires_review')
                result['verification'] = stored['document']['verification_status']
                attempt.update(status='verified' if stored['facts'] else 'document_only',
                               evidence=self.store.report_record(stored), reused=True)
                return
            conflict = next((item for item in existing if item['accession'] != record['accession']
                             and item['report_end'] == record['report_end']
                             and item['form'].removesuffix('/A') == record['form'].removesuffix('/A')), None)
            if conflict:
                raise EvidenceError('source_version_requires_review')
            facts, facts_receipt = self.source.fetch(f'{DATA}/api/xbrl/companyfacts/CIK{cik}.json')
            raw, original = self.source.fetch(url, 'html', ttl=ORIGINAL_TTL)
            result['receipts'].update(companyfacts=facts_receipt, original=original)
            payload = parse_in_worker(issuer, chosen, raw, facts, observed_at=original['observed_at'],
                                      companyfacts_sha256=facts_receipt['sha256'])
            if self.public_guard and not self.public_guard():
                raise SourceUnavailable('public_research_no_longer_admitted')
            if record['is_amendment']:
                attempt.update(status='revision_pending', candidate=self.store.stage_revision(payload))
                result['verification'] = 'revision_pending'
                return
            previous = next((item for item in existing if item['report_end'] == record['report_end']
                             and item['form'].removesuffix('/A') == record['form'].removesuffix('/A')), None)
            if previous:
                if previous['accession'] != record['accession'] or previous['sha256'] != original['sha256']:
                    raise EvidenceError('source_version_requires_review')
                stored = self.store.read(cik, previous['accession'], previous['sha256'])
                if stored.get('schema_version') == 3:
                    self.store.attest(payload)
                elif stored['facts'] != payload['facts']:
                    raise EvidenceError('immutable_evidence_conflict')
            else:
                approval = self.public_window if public_research_evidence(payload) else None
                self.store.put(payload, public_window=approval)
            result['verification'] = payload['document']['verification_status']
            result['metric_outcomes'] = payload['metric_outcomes']
            attempt.update(status='verified' if payload['facts'] else 'document_only',
                           evidence=self.store.report_record(payload))
        except SourceUnavailable as exc:
            reason = str(exc)
            attempt.update(status='blocked' if reason in ('network_disabled', 'authorization_blocked', 'rate_limited')
                           else 'retryable_failure', reason=reason)
            result['verification'] = 'source_unavailable'
            result['diagnostic'] = reason
        except sqlite3.Error:
            result['verification'] = 'storage_limit'
            attempt.update(status='storage_limit', reason='research_storage_limit')
            result['diagnostic'] = 'research_storage_limit'
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            review = record['is_amendment'] or str(exc) == 'source_version_requires_review'
            result['verification'] = 'revision_pending' if review else 'evidence_rejected'
            attempt.update(status='revision_pending' if review else 'rejected', reason=str(exc))
            result['diagnostic'] = str(exc)
