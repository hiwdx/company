"""Anonymous read-only endpoints over a release-reviewed, fixed corpus."""
from collections import OrderedDict
from datetime import datetime
from functools import lru_cache
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs

from .catalog import CIK, ROOT, normalize, search
from .domain import ACCESSION, SHA
from .discovery import (MAX_CACHE_BYTES, MAX_LEDGER_DB_BYTES, MAX_REPORT_DB_BYTES, MAX_SOURCE_DB_BYTES,
                        RESULT_TTL, Research, SourceUnavailable, reconcile_coverage)
from .maintenance import BudgetedSEC, Ledger, Paused, exclusive
from .market_navigation import search_market
from .offline_directory import FILENAME as DIRECTORY_SNAPSHOT, load as load_directory_snapshot
from .public_research_worker import run_public_task
from .public_window import PUBLIC_TASK_SECONDS, PublicOperation, PublicWindow
from .reader import read_model
from .history import history_comparison
from .sec_storage import LOCK_NAME, shared_budget
from .server import ASSETS
from .store import Store, validate_dataset

QUERY_KEYS = {'/api/search': {'q'}, '/api/navigation': {'issuer'}, '/api/reports': {'cik'},
              '/api/reader': {'cik', 'accession', 'version', 'unit'}, '/api/research': {'cik', 'accession'}}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
       "manifest-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
MAX_PUBLISHED_DB_BYTES = 64 * 1024 * 1024


def needs_history_discovery(saved):
    if not saved:
        return False
    plan = saved.get('acquisition_plan', {})
    # Older cache records predate complete-history pagination; refresh them once.
    return plan.get('coverage_state') in (None, 'incomplete')


def announcement_cache_freshness(result, clock):
    """Classify the saved directory independently of an active task's status."""
    if not isinstance(result, dict):
        return None
    saved = result.get('cached') if 'cached' in result else result
    if not isinstance(saved, dict) or not isinstance(saved.get('announcements'), dict):
        return None
    try:
        observed = datetime.fromisoformat(saved['observed_at'])
        age = clock() - observed
        if age.total_seconds() < 0:
            return 'unknown'
        return 'stale' if age >= RESULT_TTL else 'fresh'
    except (KeyError, TypeError, ValueError, OverflowError):
        return 'unknown'


class PublicResearch(Research):
    """Shared SEC cache with persistent daily budgets and issuer cooldowns."""
    REQUEST_WINDOW_SECONDS = 195
    def __init__(self, cache_path, budget_path, user_agent, *, transport=None, clock=None,
                 deadline_clock=monotonic, directory_snapshot=None, worker_snapshot_path=None,
                 public_window=None, operation=None):
        self.cache_path = cache_path
        self.budget_path = Path(budget_path)
        self.user_agent = user_agent
        self.transport = transport
        self.operation = operation
        if operation and not directory_snapshot:
            raise ValueError('continuous research requires the approved directory snapshot')
        self.task_accession = None
        self.worker_snapshot_path = worker_snapshot_path
        self.deadline_clock = deadline_clock
        self.worker_lock = self.budget_path.with_name(LOCK_NAME)
        self.ledger = Ledger(self.budget_path, **({'clock': clock} if clock else {}))
        self.recovered_ciks = self.ledger.recover_interrupted(self.worker_lock, keep_cooldown=bool(operation))
        client = BudgetedSEC(user_agent, self.ledger, transport=transport, soft_fail=True,
                             clock=self.deadline_clock, public_window=public_window)
        super().__init__(cache_path, client=client, **({'clock': clock} if clock else {}),
                         cache_db_bytes=MAX_SOURCE_DB_BYTES, report_db_bytes=MAX_REPORT_DB_BYTES,
                         directory_snapshot=directory_snapshot, public_window=public_window)

    def availability(self, cik):
        window = self.public_window
        if window:
            return self.ledger.window_reason(window, cik, window.accession)
        if self.operation:
            if cik not in self.directory_snapshot.catalogue:
                return 'issuer_not_in_official_directory'
            return self.ledger.research_reason(cik)
        return None

    def stored_reports(self, cik):
        if not self.operation:
            return super().stored_reports(cik)
        dynamic = {row['document']['accession']: Store.report_record(row)
                   for row in self.store.public_reports(cik)}
        if self.seed_store is not None:
            dynamic.update({row['accession']: row for row in self.seed_store.reports(cik)})
        return sorted(dynamic.values(), key=lambda row: (row.get('report_end', ''), row.get('published_on', '')),
                      reverse=True)

    def stored_report(self, cik, accession):
        if not self.operation:
            return super().stored_report(cik, accession)
        seed = self.seed_store.read(cik, accession) if self.seed_store is not None else None
        return seed or next((report for report in self.store.public_reports(cik)
                             if report['document']['accession'] == accession), None)

    def history(self, cik, saved=None):
        if cik not in self.directory_snapshot.catalogue:
            return []
        saved = saved if saved is not None else self.cache.report(cik) or {}
        targets = saved.get('acquisition_plan', {}).get('target_accessions', [])
        return [row for row in saved.get('history', []) if row['accession'] in targets
                and not row['is_amendment']]

    def status(self, cik, accession=None):
        if self.operation:
            if cik not in self.directory_snapshot.catalogue:
                return {'status': 'blocked', 'reason': 'issuer_not_in_official_directory'}
            if accession:
                with self.lock:
                    if cik in self.tasks and self.task_accession != accession and not self.tasks[cik].done():
                        return {'status': 'busy'}
        if self.public_window:
            with self.lock:
                current = self.tasks.get(cik)
            if current is None:
                reason = self.availability(cik)
                return {'status': 'blocked', 'reason': reason} if reason else {'status': 'not_requested'}
        result = super().status(cik)
        if self.operation and result['status'] == 'not_requested' and (reason := self.availability(cik)):
            return {'status': 'blocked', 'reason': reason}
        return result

    def submit(self, cik, accession=None):
        if not CIK.fullmatch(cik):
            raise ValueError('invalid_cik')
        with self.lock:
            window = self.public_window
            if window:
                reason = self.ledger.window_reason(window, cik, accession)
                if reason:
                    return {'status': 'blocked', 'reason': reason}
            current = self.tasks.get(cik)
            if current is not None and not current.done():
                return {'status': 'pending' if self.task_accession == accession else 'busy'}
            verified = self.stored_report(cik, accession) if accession else None
            if verified and verified.get('schema_version') != 3:
                return {'status': 'already_verified', 'accession': verified['document']['accession'], 'cik': cik}
            if self.directory_snapshot and cik not in self.directory_snapshot.catalogue:
                return {'status': 'blocked', 'reason': 'issuer_not_in_official_directory'}
            saved = None if window else self.cache.report(cik)
            if self.operation:
                if accession:
                    selected = next((row for row in self.history(cik, saved or {}) if row['accession'] == accession), None)
                    if not selected:
                        return {'status': 'blocked', 'reason': 'filing_outside_public_history'}
                    if selected['form'] not in ('10-K', '10-Q'):
                        return {'status': 'blocked', 'reason': 'unsupported_filing_form'}
                    state = reconcile_coverage((saved or {}).get('acquisition_plan'), [selected],
                                               self.stored_reports(cik), (saved or {}).get('report'))
                    if state['target_statuses'].get(accession) == 'revision_pending':
                        return {'status': 'blocked', 'reason': 'source_version_requires_review'}
                latest = (saved or {}).get('latest_accession')
                incomplete = needs_history_discovery(saved)
                if not accession and latest and not incomplete and self.is_fresh(saved) and self.stored_report(cik, latest):
                    return {'status': 'already_verified', 'accession': latest, 'cik': cik}
            incomplete = needs_history_discovery(saved)
            if not window and saved and self.is_fresh(saved) and (accession or not incomplete):
                target = accession or saved.get('latest_accession')
                report = saved.get('report', {})
                if (report.get('requested_accession') == target
                        and report.get('status') in ('verified', 'document_only', 'unsupported', 'revision_pending', 'no_filing')
                        and self.clock() - datetime.fromisoformat(report['checked_at']) < RESULT_TTL):
                    return saved
            # An explicit accession is a read/reuse request. No accession is a
            # controlled discovery refresh, even if older verified reports exist.
            if any(not task.done() for task in self.tasks.values()):
                return {'status': 'busy'}
            if self.operation:
                window = self.operation.task(cik, accession, self.ledger.clock())
            try:
                self.ledger.reserve(cik=cik, public=True, public_window=window, accession=accession)
            except Paused as exc:
                return {'status': 'blocked', 'reason': str(exc), 'cached': saved}
            except sqlite3.Error:
                return {'status': 'blocked', 'reason': 'storage_limit', 'cached': saved}
            self.tasks.clear()
            self.task_accession = accession
            try:
                self.tasks[cik] = self.pool.submit(self._run_budgeted, cik, accession, window)
            except RuntimeError:
                self.ledger.failed(cik)
                return {'status': 'blocked', 'reason': 'maintenance_worker_busy', 'cached': saved}
        return {'status': 'pending'}

    def _run_budgeted(self, cik, accession, window=None):
        window = window or self.public_window
        try:
            with exclusive(self.worker_lock) as guard:
                if not self.ledger.active(cik):
                    return {'status': 'failed', 'reason': 'interrupted_before_start'}
                if self.worker_snapshot_path:
                    result = run_public_task(self.cache_path, self.budget_path, self.seed_store.path,
                                             self.worker_snapshot_path, self.directory_snapshot.receipt['sha256'],
                                             self.user_agent, cik, accession, guard.fileno(), window)
                elif self.operation:
                    # The in-process transport is used by offline fixtures.
                    client = BudgetedSEC(self.user_agent, self.ledger, transport=self.transport, soft_fail=True,
                                         clock=self.deadline_clock, public_window=window)
                    client.set_deadline(self.deadline_clock() + PUBLIC_TASK_SECONDS)
                    research = Research(self.cache_path, client=client, clock=self.clock,
                                        directory_snapshot=self.directory_snapshot, public_window=window,
                                        cache_db_bytes=MAX_SOURCE_DB_BYTES, report_db_bytes=MAX_REPORT_DB_BYTES,
                                        public_guard=lambda: self.ledger.window_admitted(window))
                    research.seed_store = self.seed_store
                    try:
                        result = research.run(cik, accession, max_history_pages=1)
                    finally:
                        research.close()
                else:
                    self.source.client.set_deadline(self.deadline_clock() + self.REQUEST_WINDOW_SECONDS)
                    try:
                        result = super().run(cik, accession)
                    finally:
                        self.source.client.set_deadline(None)
                if result.get('verification') in ('financials_verified', 'document_verified'):
                    self.ledger.succeeded(cik)
                else:
                    self.ledger.failed(cik)
                return result
        except BaseException:
            self.ledger.failed(cik)
            raise

    def storage_usage(self):
        return {
            'source_cache_bytes': self.cache.storage_bytes(),
            'report_store_bytes': self.store.storage_bytes(),
            'budget_bytes': sum(Path(str(self.budget_path) + suffix).stat().st_size
                                for suffix in ('', '-wal', '-shm', '-journal') if Path(str(self.budget_path) + suffix).exists()),
            'limits_bytes': {'source_cache_db': MAX_SOURCE_DB_BYTES,
                             'source_body_cache': MAX_CACHE_BYTES,
                             'verified_report_store': MAX_REPORT_DB_BYTES,
                             'budget_db': MAX_LEDGER_DB_BYTES},
        }


class Limit:
    """Per-source plus process-wide token budgets with bounded memory."""
    def __init__(self, clock=monotonic, max_sources=2048):
        self.clock, self.max_sources = clock, max_sources
        self.sources = OrderedDict()
        self.overall = (30, clock())
        self.overflow = (14, clock())
        self.lock = Lock()

    @staticmethod
    def refill(bucket, current, burst, per_second):
        return min(burst, bucket[0] + (current - bucket[1]) * per_second)

    def take(self, source):
        current = self.clock()
        with self.lock:
            while self.sources and current - next(iter(self.sources.values()))[1] > 120:
                self.sources.popitem(last=False)
            overflow = source not in self.sources and len(self.sources) >= self.max_sources
            bucket = self.overflow if overflow else self.sources.get(source, (14, current))
            remaining = self.refill(bucket, current, 14, 0.6)
            global_remaining = self.refill(self.overall, current, 30, 2)
            if remaining < 1 or global_remaining < 1:
                return False
            self.overall = (global_remaining - 1, current)
            if overflow:
                self.overflow = (remaining - 1, current)
            else:
                self.sources[source] = (remaining - 1, current)
                self.sources.move_to_end(source)
            return True


def source_bucket(env, trust_fly_proxy):
    # Only the approved Fly proxy path may set Fly-Client-IP. Generic
    # X-Forwarded-* headers and caller-supplied identity are never used.
    value = (env.get('HTTP_FLY_CLIENT_IP') if trust_fly_proxy and
             env.get('HTTP_FLY_FORWARDED_PORT') == '443' else None)
    try:
        addr = ipaddress.ip_address(value or env.get('REMOTE_ADDR'))
        addr = getattr(addr, 'ipv4_mapped', None) or addr
        if addr.version == 6:
            return str(ipaddress.ip_network((addr, 64), strict=False))
        return str(addr)
    except ValueError:
        return 'unknown'


class Reader:
    def __init__(self, catalogue, store, research=None):
        self.issuers = catalogue['issuers']
        self.navigation = catalogue['navigation']
        self.store = store
        self.research = research
        self.offline_directory = None
        self.public_store = Store(research.store.path, read_only=True) if research else None
        if research is not None:
            research.seed_store = store
        allowed = {row['cik'] for row in self.issuers}
        self.reports = {cik: {} for cik in allowed}
        for data in catalogue['reports']:
            validate_dataset(data)
            doc = data['document']
            store.put(data, seed=True)
            key = (data['issuer']['cik'], doc['accession'], doc['original_sha256'])
            verified = store.read(*key)
            if verified != data:
                raise ValueError('public database integrity mismatch')
            self.reports[key[0]][key[1]] = verified
        self.default = '0000320193' if '0000320193' in self.reports else sorted(allowed)[0]

    def readable_reports(self, cik):
        """Return active seed reports plus dynamic accessions absent from that seed."""
        dynamic = self.public_store.public_reports(cik) if self.public_store else []
        return {**{data['document']['accession']: data for data in dynamic}, **self.reports.get(cik, {})}

    def read_report(self, cik, accession=None, version=None):
        """Resolve one report consistently: current seed first, then dynamic store."""
        reports = self.readable_reports(cik)
        if accession:
            data = reports.get(accession)
            if data and version and data['document']['original_sha256'] != version:
                return None
            return data
        return max(reports.values(), key=lambda row: (
            row['document']['form'] != '6-K', row['document']['report_end'],
            row['document']['published_on']), default=None)

    def search_issuers(self, text):
        market = search_market(text, self.navigation)
        if market:
            return 200, {'status': 'ok', 'scope': 'reviewed_market_navigation', 'candidates': market}
        published = {row['cik']: row for row in self.issuers}
        if self.public_store:
            for report in self.public_store.public_reports():
                issuer = report['issuer']
                published.setdefault(issuer['cik'], {**issuer, 'aliases': issuer.get('aliases', [])})
        entries = search(text, published.values())
        for entry in entries:
            entry['has_reviewed_snapshot'] = True
        if self.research and text.strip():
            try:
                official = self.research.search(text)
                seen = {row['cik'] for row in official['candidates']}
                official['candidates'] += [row for row in entries if row['cik'] not in seen]
                for candidate in official['candidates']:
                    cik = candidate['cik']
                    candidate['has_reviewed_snapshot'] = cik in published
                    window = getattr(self.research, 'public_window', None)
                    if window or getattr(self.research, 'operation', None):
                        reason = self.research.availability(cik)
                        candidate['research_available'] = reason is None
                        candidate['research_reason'] = reason
                        if reason is None:
                            candidate['research_accession'] = window.accession if window else None
                if official['candidates']:
                    official['status'] = 'ok'
                return 200, official
            except (SourceUnavailable, ValueError, KeyError, TypeError, AttributeError,
                    OSError, sqlite3.Error) as exc:
                return 200, {'status': 'ok' if entries else 'source_unavailable',
                             'scope': 'reviewed_sample_catalog',
                             'reason': 'storage_limit' if isinstance(exc, sqlite3.Error) else str(exc),
                             'candidates': entries}
        if self.offline_directory and text.strip():
            snapshot, error = self.offline_directory
            if error:
                return 200, {'status': 'ok' if entries else 'source_unavailable', 'candidates': entries,
                             'scope': 'reviewed_sample_catalog', 'reason': error}
            matches, receipt = snapshot.search(text)
            matched_ciks = {row['cik'] for row in matches}
            matches += [row for row in entries if row['cik'] not in matched_ciks]
            for candidate in matches:
                candidate['has_reviewed_snapshot'] = candidate['cik'] in published
            return 200, {'status': 'ok' if matches else 'not_found', 'scope': 'sec_directory_cache',
                         'candidates': matches, 'directory': receipt}
        return 200, {'status': 'ok' if entries else 'unsupported',
                     'scope': 'reviewed_sample_catalog', 'candidates': entries}

    @lru_cache(maxsize=96)
    def output(self, path, params):
        q = dict(params)
        if path == '/api/search':
            return self.search_issuers(q.get('q', ''))
        if path == '/api/navigation':
            for row in self.navigation:
                if row['issuer_id'] == q.get('issuer'):
                    return 200, row
            return 404, {'status': 'not_found'}
        cik, accession, version = q.get('cik'), q.get('accession'), q.get('version')
        unit = q.get('unit', 'hundred_millions')
        if ((cik is not None and not CIK.fullmatch(cik)) or (path == '/api/reports' and not cik)
                or (accession is not None and (not cik or not ACCESSION.fullmatch(accession)))
                or (version is not None and (not accession or not SHA.fullmatch(version)))
                or unit not in ('hundred_millions', 'millions')):
            return 400, {'status': 'invalid_query'}
        target_cik = cik or self.default
        if path == '/api/reports':
            rows = [Store.report_record(row) for row in self.readable_reports(target_cik).values()]
            payload = {}
            if getattr(self.research, 'operation', None):
                reason = self.research.availability(target_cik)
                known = {row['accession'] for row in rows}
                history = self.research.history(target_cik)
                saved = self.research.cache.report(target_cik) or {}
                coverage = saved.get('acquisition_plan')
                if coverage and 'coverage_state' not in coverage:
                    coverage = {**coverage, 'coverage_state': 'incomplete',
                                'annual_found': sum(row['form'] in ('10-K', '20-F', '40-F') for row in history),
                                'interim_found': sum(row['form'] == '10-Q' for row in history),
                                'amendment_accessions': []}
                if coverage:
                    coverage = reconcile_coverage(coverage, history, rows, saved.get('report'))
                    coverage['source_cutoff'] = saved.get('source_cutoff')
                    coverage['directory_date'] = saved.get('directory_date')
                    try:
                        observed = datetime.fromisoformat(saved['observed_at'])
                        coverage['stale'] = self.research.clock() - observed >= RESULT_TTL or saved.get('status') == 'stale'
                    except (KeyError, TypeError, ValueError):
                        coverage['stale'] = True
                states = (coverage or {}).get('target_statuses', {})
                labels = {'pending': 'discovered', 'failed': 'failed', 'unsupported': 'unsupported',
                          'revision_pending': 'revision_pending'}
                rows += [{**row, 'label': row['report_end'], 'status': labels.get(states.get(row['accession']), 'discovered')}
                         for row in history if row['accession'] not in known]
                payload.update(research_mode='continuous', research_reason=reason)
                if coverage:
                    payload['coverage'] = coverage
            payload['reports'] = sorted(rows, key=lambda row: (row['form'] != '6-K', row['report_end'],
                                                               row['published_on']), reverse=True)
            return 200, payload
        data = self.read_report(target_cik, accession, version)
        if data is None:
            return 404, {'status': 'not_found'}
        # Dynamic reports have not passed the pinned manual dimension review.
        # Keep the original object untouched so verified base facts remain reusable.
        if data.get('schema_version') != 2:
            data = {**data, 'narrative': [],
                    'facts': [fact for fact in data['facts'] if fact['metric'] != 'segment_revenue']}
        divisor = '1000000' if unit == 'millions' else '100000000'
        result = read_model(data, divisor)
        # Only the same approved sources used by report reading; this never starts research.
        result['history_comparison'] = history_comparison(data, self.readable_reports(target_cik).values(), divisor)
        return 200, result


def response(start, status, body, mime='application/json', cache=False, head=False):
    if not isinstance(body, bytes):
        body = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode()
    reasons = {200: 'OK', 202: 'Accepted', 400: 'Bad Request', 403: 'Forbidden',
               404: 'Not Found', 405: 'Method Not Allowed', 429: 'Too Many Requests',
               503: 'Service Unavailable'}
    headers = [('Content-Type', mime), ('Content-Length', str(len(body))),
               ('Cache-Control', 'public, max-age=60' if cache else 'no-store'),
               ('X-Robots-Tag', 'noindex, nofollow'), ('X-Content-Type-Options', 'nosniff'),
               ('Referrer-Policy', 'no-referrer'), ('Content-Security-Policy', CSP)]
    if status == 429:
        headers.append(('Retry-After', '2'))
    if status == 405:
        headers.append(('Allow', 'GET, HEAD'))
    start(f'{status} {reasons[status]}', headers)
    return [b'' if head else body]


class PublicWeb:
    def __init__(self, reader, hosts, *, trust_fly_proxy=False, limit=None, research=None):
        self.reader, self.hosts, self.trust_fly_proxy = reader, frozenset(hosts), trust_fly_proxy
        self.research = research
        self.limit = limit or Limit()
        self.assets = {path: ((ROOT / file).read_bytes(), mime) for path, (file, mime) in ASSETS.items()}
        homepage, mime = self.assets['/']
        self.assets['/'] = (homepage.replace(b'<html lang="zh-CN">', b'<html lang="zh-CN" data-runtime="public">', 1), mime)

    def storage_usage(self):
        usage = self.research.storage_usage() if self.research else {}
        usage['published_seed_db_bytes'] = self.reader.store.storage_bytes()
        release_dir = self.reader.store.path.parent
        usage['published_seed_building_bytes'] = sum(
            Path(str(release_dir / 'published.sqlite.building') + suffix).stat().st_size
            for suffix in ('', '-wal', '-shm', '-journal')
            if Path(str(release_dir / 'published.sqlite.building') + suffix).exists())
        usage['legacy_release_db_bytes'] = sum(path.stat().st_size for path in release_dir.glob('published-*.sqlite*')
                                               if path.is_file())
        usage['limits_bytes'] = {'source_cache_db': MAX_SOURCE_DB_BYTES,
                                 'verified_report_store': MAX_REPORT_DB_BYTES,
                                 'budget_db': MAX_LEDGER_DB_BYTES,
                                 **usage.get('limits_bytes', {}),
                                 'published_seed_db': MAX_PUBLISHED_DB_BYTES}
        usage['configured_main_database_page_limits_sum_bytes'] = sum(usage['limits_bytes'][key]
            for key in ('source_cache_db', 'verified_report_store', 'budget_db', 'published_seed_db'))
        return usage

    def __call__(self, env, start):
        send = lambda status, body, **kw: response(start, status, body, head=env.get('REQUEST_METHOD') == 'HEAD', **kw)
        host = env.get('HTTP_HOST')
        if host not in self.hosts or env.get('HTTP_ORIGIN') not in (None, 'https://' + host):
            return send(403, {'status': 'access_denied'})
        path, method = env['PATH_INFO'], env['REQUEST_METHOD']
        if path == '/healthz' and method in ('GET', 'HEAD'):
            return send(200, {'status': 'ready'})
        if not self.limit.take(source_bucket(env, self.trust_fly_proxy)):
            return send(429, {'status': 'rate_limited'})
        if path == '/api/research' and method == 'POST':
            if self.research is None:
                return send(404, {'status': 'not_found'})
            if (env.get('HTTP_ORIGIN') != 'https://' + host
                    or env.get('CONTENT_TYPE', '').split(';', 1)[0].strip().lower() != 'application/json'):
                return send(403, {'status': 'access_denied'})
            try:
                size = int(env.get('CONTENT_LENGTH', '0'))
                if not 1 <= size <= 512:
                    raise ValueError('invalid_request_size')
                query = json.loads(env['wsgi.input'].read(size))
                if not isinstance(query, dict) or set(query) - {'cik', 'accession'}:
                    raise ValueError('invalid_request')
                cik, accession = query.get('cik'), query.get('accession')
                if not isinstance(cik, str) or not CIK.fullmatch(cik):
                    raise ValueError('invalid_cik')
                if accession is not None and (not isinstance(accession, str) or not ACCESSION.fullmatch(accession)):
                    raise ValueError('invalid_accession')
            except (ValueError, TypeError, KeyError, OSError):
                return send(400, {'status': 'invalid_query'})
            try:
                result = self.research.submit(cik, accession)
            except (sqlite3.Error, OSError):
                return send(503, {'status': 'storage_limit'})
            if result.get('status') in ('pending', 'busy'):
                return send(202, result)
            return send(200, result)
        if path not in self.assets and path not in QUERY_KEYS and path != '/healthz':
            return send(404, {'status': 'not_found'})
        if method not in ('GET', 'HEAD'):
            return send(405, {'status': 'read_only'})
        query = env.get('QUERY_STRING', '')
        if len(query) > 1200:
            return send(400, {'status': 'invalid_query'})
        if path in self.assets:
            body, mime = self.assets[path]
            return send(200, body, mime=mime, cache=path != '/')
        try:
            raw = parse_qs(query, keep_blank_values=True, max_num_fields=4, errors='strict')
        except (ValueError, UnicodeError):
            return send(400, {'status': 'invalid_query'})
        if set(raw) - QUERY_KEYS[path] or any(len(v) != 1 for v in raw.values()):
            return send(400, {'status': 'invalid_query'})
        if 'q' in raw:
            if len(raw['q'][0]) > 100:
                return send(400, {'status': 'invalid_query'})
            raw['q'][0] = normalize(raw['q'][0])
        params = tuple(sorted((key, value[0]) for key, value in raw.items()))
        if path == '/api/research':
            if self.research is None:
                return send(404, {'status': 'not_found'})
            cik = dict(params).get('cik')
            accession = dict(params).get('accession')
            if (cik is None or not CIK.fullmatch(cik)
                    or (accession is not None and not ACCESSION.fullmatch(accession))):
                return send(400, {'status': 'invalid_query'})
            window = getattr(self.research, 'public_window', None)
            if window and cik != window.cik:
                return send(404, {'status': 'not_found'})
            try:
                result = self.research.status(cik, accession) if accession is not None else self.research.status(cik)
                freshness = announcement_cache_freshness(result, getattr(self.research, 'clock', lambda: None))
                if freshness is not None:
                    result = {**result, 'announcement_cache_freshness': freshness}
                return send(200, result)
            except (sqlite3.Error, OSError):
                return send(503, {'status': 'storage_limit'})
        dynamic = self.research is not None and path in ('/api/search', '/api/reports', '/api/reader')
        if dynamic:
            self.reader.output.cache_clear()
        try:
            if path == '/api/search' and self.reader.offline_directory:
                status, data = self.reader.search_issuers(dict(params).get('q', ''))
            else:
                status, data = self.reader.output(path, params)
        except (sqlite3.Error, OSError):
            return send(503, {'status': 'storage_limit'})
        return send(status, data, cache=(status == 200 and not dynamic))


def _remove_sqlite_family(path):
    for suffix in ('', '-wal', '-shm', '-journal'):
        candidate = Path(str(path) + suffix)
        try:
            candidate.unlink()
        except FileNotFoundError:
            pass


def _release_reader(directory, blob, research=None):
    """Build an exact release seed off to the side, then atomically replace it."""
    directory.mkdir(parents=True, exist_ok=True)
    catalogue = json.loads(blob)
    published = directory / 'published.sqlite'
    building = directory / 'published.sqlite.building'
    lock = directory / 'published-store.lock'
    with exclusive(lock):
        _remove_sqlite_family(building)
        # These are disposable seed caches from the prior per-artifact naming
        # scheme. The stable current seed remains intact until replacement.
        for old in directory.glob('published-*.sqlite*'):
            if old.is_file():
                old.unlink()
        try:
            store = Store(building, max_bytes=MAX_PUBLISHED_DB_BYTES)
            reader = Reader(catalogue, store, research)
            # Refuse to publish a partial or mixed seed if the input artifact has
            # duplicate/invalid logical report heads or a failed SQLite write.
            for cik, reports in reader.reports.items():
                persisted = {row['accession'] for row in store.reports(cik)}
                if persisted != set(reports):
                    raise ValueError('release seed does not match artifact allowlist')
            with building.open('rb') as fp:
                os.fsync(fp.fileno())
            os.replace(building, published)
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            store.path = published
        except BaseException:
            _remove_sqlite_family(building)
            raise
    return reader


def create_app():
    directory = Path(os.environ['HIWD_PUBLIC_DATA'])
    artifact = Path(os.environ['HIWD_PUBLICATION'])
    flags = os.environ.get('HIWD_FLY_PROXY', '0')
    if flags not in ('0', '1'):
        raise ValueError('invalid Fly proxy setting')
    if flags == '1':
        mounts = Path('/proc/self/mountinfo').read_text().splitlines()
        if not any(line.split()[4] == str(directory) for line in mounts):
            raise RuntimeError('a persistent volume is required')
    sec_enabled = os.environ.get('HIWD_PUBLIC_RESEARCH_ENABLED', '0')
    if sec_enabled not in ('0', '1'):
        raise ValueError('invalid SEC public research setting')
    hosts = os.environ['HIWD_PUBLIC_HOSTS'].split(',')
    if not all(re.fullmatch(r'(?:[a-z0-9-]+\.)+[a-z0-9-]+|127\.0\.0\.1:\d{2,5}', h) for h in hosts):
        raise ValueError('invalid public host list')
    blob = artifact.read_bytes()
    snapshot_path = directory / DIRECTORY_SNAPSHOT
    offline_directory = load_directory_snapshot(snapshot_path)
    cache_path = directory / 'sec-research.sqlite'
    research = None
    if sec_enabled == '1':
        user_agent = os.environ.get('SEC_USER_AGENT')
        if not user_agent:
            raise ValueError('SEC_USER_AGENT secret is required when public research is enabled')
        if flags != '1':
            raise ValueError('public SEC research requires the approved persistent Fly volume')
        mode = os.environ.get('HIWD_PUBLIC_SEC_RESEARCH_MODE', 'single')
        single = os.environ.get('HIWD_PUBLIC_SEC_RESEARCH_WINDOW', '')
        continuous = os.environ.get('HIWD_PUBLIC_SEC_RESEARCH_OPERATION', '')
        release = os.environ.get('HIWD_RELEASE_SHA')
        if mode == 'single' and not continuous:
            window, operation = PublicWindow.parse(single, release), None
        elif mode == 'continuous' and not single:
            window, operation = None, PublicOperation.parse(continuous, release)
        else:
            raise ValueError('invalid public SEC research mode')
        snapshot, error = offline_directory
        if not error and (operation or window.cik in snapshot.catalogue):
            research = PublicResearch(cache_path, shared_budget(directory), user_agent,
                                      directory_snapshot=snapshot, worker_snapshot_path=snapshot_path,
                                      public_window=window, operation=operation)
    reader = _release_reader(directory, blob, research)
    reader.public_store = Store(str(cache_path) + '.reports.sqlite', read_only=True)
    if research is None:
        reader.offline_directory = offline_directory
    return PublicWeb(reader, hosts, trust_fly_proxy=flags == '1', research=research)
