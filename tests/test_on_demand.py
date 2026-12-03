"""Offline fixtures for the on-demand flow. Real filings are checked separately."""
from datetime import datetime, timedelta, timezone
import copy
from io import BytesIO
from hashlib import sha256
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

from hiwd_company.auto_facts import extract
from hiwd_company.discovery import (Cache, Research, Source, SourceUnavailable, directory,
                                    history_targets_satisfied, query_directory, reconcile_coverage)
from hiwd_company.domain import EvidenceError
from hiwd_company.filings import announcement_window, collect_window, periodic_filings
from hiwd_company.reader import read_model
from hiwd_company.parse_worker import parse_in_worker
from hiwd_company.sec import DIRECTORY_URL, SourceResult
from hiwd_company.server import handler_for
from hiwd_company.store import Store, validate_dataset
from hiwd_company.public_web import PublicResearch, PublicWeb, Reader, _release_reader, create_app
from hiwd_company.publication import build
from hiwd_company.maintenance import BudgetedSEC, Ledger
from hiwd_company.offline_directory import Snapshot, export_snapshot, load
from hiwd_company.public_research_worker import UPSTREAM_REQUESTS
from hiwd_company.public_window import PublicOperation, PublicWindow

CIK = '0000001001'
ACC = '0000001001-26-000002'
STAMP = '2026-11-27T09:10:00+00:00'
START, END = '2025-10-01', '2026-09-30'
FILING = {'accessionNumber': ACC, 'filingDate': '2026-11-09', 'reportDate': END, 'form': '10-K', 'primaryDocument': 'new-20260930.htm'}
ISSUER = {'cik': CIK, 'name': 'Unknown Placeholder Stores', 'label': 'Unknown Placeholder Stores',
          'securities': [{'ticker': 'ZZQQ', 'exchange': 'Nasdaq', 'type': 'SEC 挂牌证券'}]}
DIRECTORY = {'fields': ['cik', 'name', 'ticker', 'exchange'],
             'data': [[1001, 'Unknown Placeholder Stores', 'ZZQQ', 'Nasdaq'],
                      [1002, 'Unknown Placeholder Industries', 'ZWQQ', 'NYSE']]}


def financial_document(extra='', metadata_cik=CIK):
    return (f'''<html><ix:header><ix:hidden>
      <ix:nonNumeric name="dei:EntityCentralIndexKey" contextRef="year">{metadata_cik}</ix:nonNumeric>
      <ix:nonNumeric name="dei:DocumentType" contextRef="year">10-K</ix:nonNumeric>
      <ix:nonNumeric name="dei:DocumentFiscalPeriodFocus" contextRef="year">FY</ix:nonNumeric>
    </ix:hidden><ix:resources>
      <xbrli:context id="year"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">{CIK}</xbrli:identifier></xbrli:entity>
      <xbrli:period><xbrli:startDate>{START}</xbrli:startDate><xbrli:endDate>{END}</xbrli:endDate></xbrli:period></xbrli:context>
      <xbrli:context id="end"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">{CIK}</xbrli:identifier></xbrli:entity>
      <xbrli:period><xbrli:instant>{END}</xbrli:instant></xbrli:period></xbrli:context>
      <xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
    </ix:resources></ix:header>
    <table><tr><th>Total assets</th><td><ix:nonFraction id="portable-asset" name="us-gaap:Assets" contextRef="end" unitRef="usd" scale="6" format="ixt:num-dot-decimal">930</ix:nonFraction></td></tr>
      <tr><th>Total liabilities and equity</th><td>930</td></tr></table>
    <table><tr><th>Revenues</th><td><ix:nonFraction id="portable-sale" name="us-gaap:Revenues" contextRef="year" unitRef="usd" scale="6" format="ixt:num-dot-decimal">615</ix:nonFraction>{extra}</td></tr>
      <tr><th>Income tax expense</th><td>30</td></tr><tr><th>Net income</th><td>160</td></tr>
    </table></html>''').encode()


def companyfacts(*, wrong_amount=False, wrong_accession=False):
    def point(value, start=None):
        return {'end': END, 'filed': FILING['filingDate'], 'form': '10-K', 'val': value,
                'accn': '0000001001-25-000002' if wrong_accession and start else ACC, **({'start': start} if start else {})}
    return {'cik': 1001, 'facts': {'us-gaap': {
        'Assets': {'units': {'USD': [point(930000000)]}},
        'Revenues': {'units': {'USD': [point(999000000 if wrong_amount else 615000000, START)]}},
    }}}


def extracted(html=None, cf=None):
    html = html if html is not None else financial_document()
    cf = cf if cf is not None else companyfacts()
    return extract(ISSUER, FILING, html, cf, observed_at=STAMP,
                   companyfacts_sha256=sha256(json.dumps(cf).encode()).hexdigest())


def arrays(*rows):
    return {k: [row.get(k, '') for row in rows] for k in (*FILING, 'items')}


class AutomaticExtractionTests(unittest.TestCase):
    def test_unseen_issuer_locators_and_values_generated_from_sources(self):
        result = validate_dataset(extracted())
        self.assertEqual(result['dataset_kind'], 'real_official_auto_verified')
        self.assertEqual({f['metric']: f['anchor'] for f in result['facts']},
                         {'revenue': 'portable-sale', 'assets': 'portable-asset'})
        self.assertEqual(read_model(result)['rows'][0]['current_display'], '6.15')
        self.assertEqual(result['narrative'], [])

    def test_mismatching_original_and_wrong_accession_hide_values(self):
        for cf, expected in [(companyfacts(wrong_amount=True), 'companyfacts_mismatch'),
                             (companyfacts(wrong_accession=True), 'missing_same_filing_companyfacts')]:
            result = extracted(cf=cf)
            self.assertEqual({f['metric'] for f in result['facts']}, {'assets'})
            self.assertEqual(result['metric_outcomes'][0]['status'], expected)

    def test_distinct_same_period_values_are_rejected_even_when_one_matches(self):
        conflict = ('<ix:nonFraction id="other" name="us-gaap:Revenues" contextRef="year" unitRef="usd" '
                    'scale="6" format="ixt:num-dot-decimal">999</ix:nonFraction>')
        result = extracted(financial_document(conflict))
        self.assertEqual(result['metric_outcomes'][0]['status'], 'conflicting_original_values')

    def test_document_subject_and_nonstandard_format_rejected(self):
        with self.assertRaisesRegex(EvidenceError, 'document_subject_or_form_mismatch'):
            extracted(financial_document(metadata_cik='0000002002'))
        raw = financial_document().replace(b'format="ixt:num-dot-decimal">615',
                                            b'format="ixt:unknown">615')
        self.assertEqual(extracted(raw)['metric_outcomes'][0]['status'], 'unsupported_original_number')

    def test_subprocess_accepts_exact_source_bytes_and_rejects_wrong_receipt(self):
        raw = json.dumps(companyfacts()).encode()
        data = parse_in_worker(ISSUER, FILING, financial_document(), raw, observed_at=STAMP,
                               companyfacts_sha256=sha256(raw).hexdigest())
        self.assertEqual(len(data['facts']), 2)
        with self.assertRaisesRegex(EvidenceError, 'companyfacts_receipt_mismatch'):
            parse_in_worker(ISSUER, FILING, financial_document(), raw, observed_at=STAMP,
                            companyfacts_sha256='0' * 64)

    def test_duplicate_anchor_does_not_become_a_linked_fact(self):
        duplicate = financial_document().replace(b'<table>', b'<div id="portable-sale"></div><table>')
        result = extracted(duplicate)
        self.assertEqual({f['metric'] for f in result['facts']}, {'assets'})


class PublicSECResearchE2ETests(unittest.TestCase):
    def window(self, moment, accession=ACC):
        return PublicWindow('fixture-public-window', 'a' * 40, CIK, accession,
                            int(moment.timestamp()) - 60, int(moment.timestamp()) + 900)

    def response_app(self, app, path, *, method='GET', query=None, body=None, host='company.hiwd.com'):
        from urllib.parse import urlencode
        status = []
        env = {'PATH_INFO': path, 'REQUEST_METHOD': method, 'QUERY_STRING': urlencode(query or {}),
               'HTTP_HOST': host, 'REMOTE_ADDR': '192.0.2.45',
               'CONTENT_TYPE': 'application/json' if body is not None else '',
               'CONTENT_LENGTH': str(len(body)) if body is not None else '0',
               'wsgi.input': BytesIO(body or b'')}
        if method == 'POST':
            env['HTTP_ORIGIN'] = 'https://' + host
        result = b''.join(app(env, lambda line, _headers: status.append(int(line.split()[0]))))
        return status[0], json.loads(result) if result else None

    def offline_transport(self, *, directory_status=200, ticker='ZZQQ', history_page_count=0, extra=None):
        issuer = {**ISSUER, 'name': 'Previously Unknown Inc', 'label': 'Previously Unknown Inc'}
        issuer['securities'] = [{'ticker': ticker, 'exchange': 'Nasdaq', 'type': 'SEC 挂牌证券'}]
        accession = ACC
        filing = {**FILING, 'primaryDocument': 'new-20260930.htm'}
        directory_body = json.dumps({'fields': ['cik', 'name', 'ticker', 'exchange'],
                                     'data': [[1001, 'Previously Unknown Inc', ticker, 'Nasdaq']] }).encode()
        history = []
        for number in range(1, history_page_count + 1):
            year = 2026 - number
            filing_date = f'{year}-01-09'
            history_row = {'accessionNumber': f'0000001001-{str(year)[-2:]}-00000{number}',
                           'filingDate': filing_date, 'reportDate': f'{year-1}-12-31',
                           'form': '10-K', 'primaryDocument': f'prior-{year}.htm'}
            name = f'CIK{CIK}-submissions-{number:03}.json'
            history.append({'name': name, 'filingFrom': filing_date,
                            'filingTo': filing_date, 'filingCount': 1})
        index = {'cik': 1001, 'name': issuer['name'], 'tickers': [ticker], 'sic': '5000',
                 'sicDescription': 'Retail', 'filings': {'recent': arrays(filing), 'files': history}}
        facts = json.dumps(companyfacts()).encode()
        archive = (f"https://www.sec.gov/Archives/edgar/data/{int(CIK)}/"
                   f"{accession.replace('-', '')}/{filing['primaryDocument']}")
        payloads = {
            DIRECTORY_URL: directory_body,
            f'https://data.sec.gov/submissions/CIK{CIK}.json': json.dumps(index).encode(),
            f'https://data.sec.gov/api/xbrl/companyfacts/CIK{CIK}.json': facts,
            archive: financial_document(),
        }
        for number, descriptor in enumerate(history, 1):
            year = 2026 - number
            filing_date = f'{year}-01-09'
            row = {'accessionNumber': f'0000001001-{str(year)[-2:]}-00000{number}',
                   'filingDate': filing_date, 'reportDate': f'{year-1}-12-31',
                   'form': '10-K', 'primaryDocument': f'prior-{year}.htm'}
            payloads[f"https://data.sec.gov/submissions/{descriptor['name']}"] = json.dumps(arrays(row)).encode()
        payloads.update(extra or {})

        class Response:
            status = 200
            headers = {'Date': 'Fri, 27 Nov 2026 09:10:00 GMT'}
            def __init__(self, body, content_type):
                self.body = body
                self.headers = {**self.headers, 'Content-Type': content_type}
            def read(self, _size=-1): return self.body
            def __enter__(self): return self
            def __exit__(self, *_args): return False

        class Transport:
            def __init__(self):
                self.calls = []
                self.directory_status = directory_status
            def open(self, request, timeout):
                url = request.full_url
                self.calls.append(url)
                if url == DIRECTORY_URL and self.directory_status != 200:
                    raise HTTPError(url, self.directory_status, 'denied', {'Content-Type': 'text/html'}, None)
                if url not in payloads:
                    raise AssertionError('unexpected SEC request: ' + url)
                mime = 'text/html' if url.endswith('.htm') else 'application/json'
                return Response(payloads[url], mime)

        return Transport()

    def test_pending_and_failed_status_report_cached_announcement_age_without_network(self):
        from concurrent.futures import Future
        with tempfile.TemporaryDirectory() as tmp:
            now = [datetime.fromisoformat(STAMP)]
            root = Path(tmp)
            research = Research(root / 'cache.sqlite', clock=lambda: now[0])
            self.addCleanup(research.close)
            cached = {'status': 'complete', 'freshness': 'fresh', 'issuer': {'cik': CIK},
                      'observed_at': STAMP, 'announcements': {'start': '2026-08-30',
                          'end': '2026-11-27', 'state': 'observed', 'entries': []}}
            research.cache.save_report(CIK, cached)
            app = PublicWeb(Reader(build(), Store(root / 'published.sqlite'), research),
                            ('company.hiwd.com',), research=research)
            task = Future()
            research.tasks[CIK] = task
            with patch.object(research.source, 'fetch', side_effect=AssertionError('unexpected SEC request')) as fetch:
                status, pending = self.response_app(app, '/api/research', query={'cik': CIK})
                self.assertEqual((status, pending['status'], pending['announcement_cache_freshness']),
                                 (200, 'pending', 'fresh'))
                now[0] += timedelta(hours=6)
                status, pending = self.response_app(app, '/api/research', query={'cik': CIK})
                self.assertEqual((status, pending['status'], pending['announcement_cache_freshness']),
                                 (200, 'pending', 'stale'))
                task.set_exception(SourceUnavailable('fetch_failed'))
                status, failed = self.response_app(app, '/api/research', query={'cik': CIK})
                self.assertEqual((status, failed['status'], failed['announcement_cache_freshness']),
                                 (200, 'failed', 'stale'))
                self.assertEqual(failed['cached']['freshness'], 'fresh')
                fetch.assert_not_called()
            from hiwd_company.public_web import announcement_cache_freshness
            self.assertEqual(announcement_cache_freshness({'cached': {**cached, 'observed_at': 'bad'}},
                                                           lambda: now[0]), 'unknown')
            self.assertEqual(announcement_cache_freshness({'cached': {**cached,
                'observed_at': (now[0] + timedelta(seconds=1)).isoformat()}}, lambda: now[0]), 'unknown')

    def test_continuous_operation_admits_multiple_issuers_and_explicit_historical_reports(self):
        prior = {**FILING, 'accessionNumber': f'{CIK}-25-000003', 'filingDate': '2025-11-09',
                 'reportDate': '2025-09-30', 'primaryDocument': 'prior.htm'}
        additional = [
            (f'{CIK}-24-000001', '2024-11-27', '2024-09-30', '10-K'),
            (f'{CIK}-23-000001', '2023-11-27', '2023-09-30', '10-K'),
            (f'{CIK}-26-000010', '2026-08-10', '2026-06-30', '10-Q'),
            (f'{CIK}-26-000009', '2026-05-10', '2026-03-31', '10-Q'),
            (f'{CIK}-26-000008', '2026-02-10', '2025-12-31', '10-Q'),
            (f'{CIK}-25-000007', '2025-08-10', '2025-06-30', '10-Q'),
            (f'{CIK}-25-000006', '2025-05-10', '2025-03-31', '10-Q'),
            (f'{CIK}-26-000007', '2026-09-10', '2026-08-31', '6-K'),
            (f'{CIK}-25-000009', '2025-12-09', '2025-09-30', '10-K/A'),
        ]
        more = [{**FILING, 'accessionNumber': acc, 'filingDate': filed, 'reportDate': end,
                 'form': form, 'primaryDocument': f'file-{index}.htm'}
                for index, (acc, filed, end, form) in enumerate(additional)]
        second_cik = '0000001002'
        second = {**FILING, 'accessionNumber': f'{second_cik}-26-000002'}
        raw = json.dumps(DIRECTORY).encode()
        encoded_facts = companyfacts()
        for units in encoded_facts['facts']['us-gaap'].values():
            points = units['units']['USD']
            older = {**points[0], 'filed': prior['filingDate'], 'end': prior['reportDate'],
                     'accn': prior['accessionNumber']}
            if 'start' in older:
                older['start'] = '2024-10-01'
            points.append(older)

        def index(cik, ticker, filings):
            return json.dumps({'cik': int(cik), 'name': 'Unknown reported issuer', 'tickers': [ticker],
                               'sic': '5000', 'filings': {'recent': arrays(*filings), 'files': []}}).encode()

        def original(cik, filing):
            acc = filing['accessionNumber'].replace('-', '')
            return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc}/{filing['primaryDocument']}"

        extra = {
            f'https://data.sec.gov/submissions/CIK{CIK}.json': index(CIK, 'ZZQQ', [FILING, prior, *more]),
            f'https://data.sec.gov/submissions/CIK{second_cik}.json': index(second_cik, 'ZWQQ', [second]),
            f'https://data.sec.gov/api/xbrl/companyfacts/CIK{CIK}.json': json.dumps(encoded_facts).encode(),
            f'https://data.sec.gov/api/xbrl/companyfacts/CIK{second_cik}.json':
                json.dumps({**companyfacts(), 'cik': 1002}).replace(CIK, second_cik).encode(),
            original(CIK, prior): financial_document().replace(START.encode(), b'2024-10-01')
                .replace(END.encode(), prior['reportDate'].encode()),
            original(second_cik, second): financial_document().replace(CIK.encode(), second_cik.encode()),
        }
        with tempfile.TemporaryDirectory() as tmp, patch('hiwd_company.sec.time.sleep'):
            current = [datetime.fromisoformat(STAMP)]
            clock = lambda: current[0]
            root = Path(tmp)
            receipt = {'url': DIRECTORY_URL, 'status': 'ok', 'http_status': 200, 'mime': 'application/json',
                       'sha256': sha256(raw).hexdigest(), 'bytes': len(raw), 'observed_at': STAMP,
                       'server_date': 'Fri, 27 Nov 2026 09:10:00 GMT'}
            snapshot = Snapshot(raw, receipt, clock=clock)
            transport = self.offline_transport(extra=extra)
            operation = PublicOperation('reviewed-release', 'a' * 40)
            research = PublicResearch(root / 'sec-research.sqlite', root / 'budget.sqlite',
                                      'hiwd company test ops@example.invalid', transport=transport,
                                      clock=clock, directory_snapshot=snapshot, operation=operation)
            self.addCleanup(research.close)
            artifact = build()
            app = PublicWeb(Reader(artifact, Store(root / 'published.sqlite'), research),
                            ('company.hiwd.com',), research=research)

            def submit(cik, accession=None):
                return self.response_app(app, '/api/research', method='POST',
                                         body=json.dumps({'cik': cik, 'accession': accession}).encode())

            prior_id = prior['accessionNumber']
            self.assertEqual(submit(CIK, prior_id)[1]['reason'], 'filing_outside_public_history')
            self.assertEqual(submit('0000009999')[1]['reason'], 'issuer_not_in_official_directory')
            self.assertEqual(transport.calls, [])
            self.assertEqual(submit(CIK), (202, {'status': 'pending'}))
            self.assertEqual(research.tasks[CIK].result(timeout=10)['verification'], 'financials_verified')
            listing = self.response_app(app, '/api/reports', query={'cik': CIK})[1]
            self.assertEqual(listing['research_mode'], 'continuous')
            self.assertEqual(sum(row['form'] == '10-K' for row in listing['reports']), 3)
            self.assertEqual(sum(row['form'] == '10-Q' for row in listing['reports']), 4)
            self.assertTrue(all(row['status'] == 'discovered' for row in listing['reports'] if row['accession'] != ACC))
            self.assertEqual(submit(CIK)[1]['status'], 'already_verified')
            self.assertEqual(submit(CIK, prior_id)[1]['reason'], 'same_issuer_already_checked_or_cooling_down')
            self.assertEqual(len(transport.calls), 3)
            self.assertEqual(submit(second_cik), (202, {'status': 'pending'}))
            self.assertEqual(research.tasks[second_cik].result(timeout=10)['verification'], 'financials_verified')

            current[0] += timedelta(hours=6)
            self.assertEqual(submit(CIK, prior_id), (202, {'status': 'pending'}))
            self.assertEqual(research.tasks[CIK].result(timeout=10)['verification'], 'financials_verified')
            saved = self.response_app(app, '/api/reader', query={'cik': CIK, 'accession': prior_id})[1]
            self.assertEqual(saved['document']['accession'], prior_id)
            self.assertEqual(self.response_app(app, '/api/reader', query={'cik': CIK})[1]['document']['accession'], ACC)
            self.assertEqual(submit(CIK, prior_id)[1]['status'], 'already_verified')
            self.assertEqual(submit(CIK, more[0]['accessionNumber'])[1]['reason'], 'daily_task_budget')
            self.assertNotIn(DIRECTORY_URL, transport.calls)
            self.assertEqual(len(transport.calls), 9)
            with research.ledger.connection() as db:
                grants = db.execute('SELECT task_id FROM public_operation_tasks WHERE operation_id=?',
                                    (operation.authorization_id,)).fetchall()
                self.assertEqual(len(grants), 3)
                self.assertEqual(db.execute('SELECT tasks,requests FROM spend').fetchone(), (3, 9))
            with research.store.connect() as db:
                published = db.execute('SELECT authorization_id FROM public_report_approvals').fetchall()
            self.assertCountEqual(grants, published)
            research.close()

            artifact_path = root / 'artifact.json'
            artifact_path.write_text(json.dumps(artifact))
            with patch.dict(os.environ, {'HIWD_PUBLIC_DATA': str(root), 'HIWD_PUBLICATION': str(artifact_path),
                                         'HIWD_FLY_PROXY': '0', 'HIWD_PUBLIC_HOSTS': 'company.hiwd.com',
                                         'HIWD_PUBLIC_RESEARCH_ENABLED': '0'}):
                off = create_app()
                self.assertEqual(self.response_app(off, '/api/reader', query={
                    'cik': CIK, 'accession': prior_id, 'version': saved['document']['original_sha256']}), (200, saved))
                self.assertEqual(self.response_app(off, '/api/research', query={'cik': CIK})[0], 404)

    def test_archive_discovery_advances_across_tasks_without_refetching_cached_pages(self):
        raw = json.dumps(DIRECTORY).encode()
        clock_value = [datetime.fromisoformat(STAMP)]
        clock = lambda: clock_value[0]
        receipt = {'url': DIRECTORY_URL, 'status': 'ok', 'http_status': 200, 'mime': 'application/json',
                   'sha256': sha256(raw).hexdigest(), 'bytes': len(raw), 'observed_at': STAMP,
                   'server_date': 'Fri, 27 Nov 2026 09:10:00 GMT'}
        snapshot = Snapshot(raw, receipt, clock=clock)
        with tempfile.TemporaryDirectory() as tmp, patch('hiwd_company.sec.time.sleep'):
            root = Path(tmp)
            transport = self.offline_transport(history_page_count=2)
            research = PublicResearch(root / 'sec.sqlite', root / 'budget.sqlite',
                                      'hiwd company test ops@example.invalid', transport=transport, clock=clock,
                                      directory_snapshot=snapshot, operation=PublicOperation('history', 'a' * 40))
            self.addCleanup(research.close)
            app = PublicWeb(Reader(build(), Store(root / 'seed.sqlite'), research),
                            ('company.hiwd.com',), research=research)
            submit = lambda: self.response_app(app, '/api/research', method='POST',
                                               body=json.dumps({'cik': CIK}).encode())
            self.assertEqual(submit()[1]['status'], 'pending')
            first = research.tasks[CIK].result(timeout=10)
            self.assertEqual(first['verification'], 'financials_verified')
            self.assertEqual(first['acquisition_plan']['coverage_state'], 'incomplete')
            self.assertIn(ACC, first['acquisition_plan']['verified_accessions'])
            self.assertNotIn(ACC, first['acquisition_plan']['pending_accessions'])
            self.assertEqual(len(transport.calls), 4)
            first_page = f'https://data.sec.gov/submissions/CIK{CIK}-submissions-001.json'
            second_page = f'https://data.sec.gov/submissions/CIK{CIK}-submissions-002.json'
            self.assertIn(first_page, transport.calls)
            self.assertNotIn(second_page, transport.calls)
            before = len(transport.calls)
            read = self.response_app(app, '/api/reader', query={'cik': CIK, 'accession': ACC})
            self.assertEqual(read[0], 200)
            self.assertEqual(len(transport.calls), before)
            clock_value[0] += timedelta(hours=6)
            self.assertEqual(submit()[1]['status'], 'pending')
            second = research.tasks[CIK].result(timeout=10)
            self.assertEqual(second['acquisition_plan']['coverage_state'], 'exhausted')
            self.assertEqual(second['acquisition_plan']['annual_found'], 3)
            self.assertEqual(second['acquisition_plan']['interim_found'], 0)
            self.assertEqual(transport.calls.count(first_page), 1)
            self.assertEqual(transport.calls.count(second_page), 1)
            self.assertEqual(second['report']['status'], 'verified')
            self.assertTrue(second['report']['reused'])
            self.assertLessEqual(len(transport.calls) - before, 4)
            listing = self.response_app(app, '/api/reports', query={'cik': CIK})[1]
            self.assertEqual(listing['coverage']['annual_found'], 3)
            with research.ledger.connection() as db:
                self.assertEqual(db.execute('SELECT tasks FROM spend').fetchone()[0], 2)

    def test_invalid_cached_archive_is_quarantined_and_recovers_after_restart(self):
        raw = json.dumps(DIRECTORY).encode()
        current = [datetime.fromisoformat(STAMP)]
        clock = lambda: current[0]
        receipt = {'url': DIRECTORY_URL, 'status': 'ok', 'http_status': 200, 'mime': 'application/json',
                   'sha256': sha256(raw).hexdigest(), 'bytes': len(raw), 'observed_at': STAMP,
                   'server_date': 'Fri, 27 Nov 2026 09:10:00 GMT'}
        snapshot = Snapshot(raw, receipt, clock=clock)
        page = f'https://data.sec.gov/submissions/CIK{CIK}-submissions-001.json'
        with tempfile.TemporaryDirectory() as tmp, patch('hiwd_company.sec.time.sleep'):
            root = Path(tmp)
            transport = self.offline_transport(history_page_count=1)
            original_open = transport.open
            def malformed_once(request, timeout):
                response = original_open(request, timeout)
                if request.full_url == page and transport.calls.count(page) == 1:
                    response.body = b'{"form":[]}'
                return response
            transport.open = malformed_once
            args = (root / 'sec.sqlite', root / 'budget.sqlite', 'hiwd company test ops@example.invalid')
            opts = dict(transport=transport, clock=clock, directory_snapshot=snapshot,
                        operation=PublicOperation('history', 'a' * 40))
            research = PublicResearch(*args, **opts)
            self.assertEqual(research.submit(CIK)['status'], 'pending')
            first = research.tasks[CIK].result(timeout=10)
            self.assertEqual(first['acquisition_plan']['coverage_state'], 'incomplete')
            self.assertTrue(first['history_window']['rejected_pages'])
            self.assertIsNone(research.cache.raw(page))
            self.assertTrue(research.cache.failure(page)['status'].startswith('invalid_history_page:'))
            self.assertEqual(transport.calls.count(page), 1)
            calls = len(transport.calls)
            with self.assertRaises(SourceUnavailable):
                research.source.fetch(page, ttl=timedelta(days=7))
            self.assertEqual(len(transport.calls), calls)
            research.close()
            current[0] += timedelta(hours=6)
            restarted = PublicResearch(*args, **opts)
            self.addCleanup(restarted.close)
            self.assertEqual(restarted.submit(CIK)['status'], 'pending')
            second = restarted.tasks[CIK].result(timeout=10)
            self.assertEqual(second['acquisition_plan']['coverage_state'], 'exhausted')
            self.assertEqual(transport.calls.count(page), 2)
            self.assertIsNotNone(restarted.cache.raw(page))
            self.assertLessEqual(len(transport.calls) - calls, 4)
            self.assertIn(ACC, second['acquisition_plan']['verified_accessions'])
            self.assertTrue(second['report']['reused'])
            old_summary = copy.deepcopy(second)
            old_summary['observed_at'] = STAMP
            old_summary['acquisition_plan']['verified_accessions'] = []
            old_summary['acquisition_plan']['pending_accessions'] = [ACC]
            restarted.cache.save_report(CIK, old_summary)
            app = PublicWeb(Reader(build(), Store(root / 'seed.sqlite'), restarted),
                            ('company.hiwd.com',), research=restarted)
            listing = self.response_app(app, '/api/reports', query={'cik': CIK})[1]
            self.assertIn(ACC, listing['coverage']['verified_accessions'])
            self.assertNotIn(ACC, listing['coverage']['pending_accessions'])
            self.assertTrue(listing['coverage']['stale'])
            self.assertEqual(listing['coverage']['source_cutoff'], '2026-11-27')
            self.assertEqual(len(transport.calls), calls + 2)
            conflict = {**next(row for row in second['history'] if row['accession'] == ACC),
                        'accession': f'{CIK}-26-000099'}
            conflict_summary = copy.deepcopy(second)
            conflict_summary['history'].append(conflict)
            conflict_summary['acquisition_plan']['target_accessions'] = [conflict['accession']]
            restarted.cache.save_report(CIK, conflict_summary)
            self.assertEqual(restarted.submit(CIK, conflict['accession'])['reason'], 'source_version_requires_review')
            app = PublicWeb(Reader(build(), Store(root / 'seed.sqlite'), restarted),
                            ('company.hiwd.com',), research=restarted)
            listing = self.response_app(app, '/api/reports', query={'cik': CIK})[1]
            self.assertEqual(listing['coverage']['review_pending_accessions'], [conflict['accession']])
            self.assertEqual(next(row['status'] for row in listing['reports'] if row['accession'] == conflict['accession']), 'revision_pending')
            self.assertEqual(self.response_app(app, '/api/reader', query={'cik': CIK, 'accession': ACC})[0], 200)
            self.assertEqual(len(transport.calls), calls + 2)

    def test_targets_count_distinct_actual_periods_and_keep_revisions_separate(self):
        filings = [FILING]
        for number, (filed, end, form) in enumerate([
            ('2025-11-09', '2025-09-30', '10-K'),
            ('2024-11-09', '2024-09-30', '10-K'),
            ('2026-11-15', '2026-09-30', '10-K/A'),
            ('2026-11-10', '2025-09-30', '10-K'),
            ('2026-08-09', '2026-06-30', '10-Q'),
            ('2026-05-09', '2026-03-31', '10-Q'),
            ('2026-02-09', '2025-12-31', '10-Q'),
            ('2025-08-09', '2025-06-30', '10-Q'),
            ('2025-05-09', '2025-03-31', '10-Q'),
        ], 10):
            filings.append({**FILING, 'accessionNumber': f'{CIK}-26-{number:06}',
                            'filingDate': filed, 'reportDate': end, 'form': form,
                            'primaryDocument': f'doc-{number}.htm'})
        name = f'CIK{CIK}-submissions-001.json'
        index = {'cik': int(CIK), 'name': 'Unknown Placeholder Stores', 'tickers': ['ZZQQ'],
                 'filings': {'recent': arrays(*filings), 'files': [{'name': name,
                 'filingFrom': '2023-02-01', 'filingTo': '2024-01-02', 'filingCount': 1}]}}
        raw = json.dumps(DIRECTORY).encode()
        receipt = {'url': DIRECTORY_URL, 'status': 'ok', 'http_status': 200, 'mime': 'application/json',
                   'sha256': sha256(raw).hexdigest(), 'bytes': len(raw), 'observed_at': STAMP,
                   'server_date': 'Fri, 27 Nov 2026 09:10:00 GMT'}
        with tempfile.TemporaryDirectory() as tmp, patch('hiwd_company.sec.time.sleep'):
            root = Path(tmp)
            transport = self.offline_transport(extra={f'https://data.sec.gov/submissions/CIK{CIK}.json': json.dumps(index).encode()})
            snapshot = Snapshot(raw, receipt, clock=lambda: datetime.fromisoformat(STAMP))
            research = PublicResearch(root / 'sec.sqlite', root / 'budget.sqlite',
                                      'hiwd company test ops@example.invalid', transport=transport,
                                      clock=lambda: datetime.fromisoformat(STAMP), directory_snapshot=snapshot,
                                      operation=PublicOperation('history', 'a' * 40))
            self.addCleanup(research.close)
            self.assertEqual(research.submit(CIK)['status'], 'pending')
            result = research.tasks[CIK].result(timeout=10)
            plan = result['acquisition_plan']
            self.assertEqual((plan['annual_found'], plan['interim_found']), (3, 4))
            self.assertEqual(len(plan['target_accessions']), 7)
            self.assertEqual(len(plan['amendment_accessions']), 1)
            self.assertNotIn(plan['amendment_accessions'][0], plan['target_accessions'])
            self.assertEqual(plan['coverage_state'], 'sufficient')
            self.assertNotIn(f'https://data.sec.gov/submissions/{name}', transport.calls)
            self.assertEqual(len(transport.calls), 3)

    def test_real_public_research_pipeline_persists_and_resumes_without_sec_calls(self):
        with tempfile.TemporaryDirectory() as root, patch('hiwd_company.sec.time.sleep'):
            current = [datetime.fromisoformat(STAMP)]
            clock = lambda: current[0]
            root = Path(root)
            transport = self.offline_transport()
            cache_path, budget_path = root / 'sec-research.sqlite', root / 'maintenance/budget.sqlite'
            window = self.window(clock())
            raw = json.dumps({'fields': ['cik', 'name', 'ticker', 'exchange'],
                              'data': [[1001, 'Previously Unknown Inc', 'ZZQQ', 'Nasdaq']]}).encode()
            snapshot = Snapshot(raw, {'url': DIRECTORY_URL, 'status': 'ok', 'http_status': 200,
                                      'mime': 'application/json', 'sha256': sha256(raw).hexdigest(),
                                      'bytes': len(raw), 'observed_at': STAMP,
                                      'server_date': 'Fri, 27 Nov 2026 09:10:00 GMT'}, clock=clock)
            research = PublicResearch(cache_path, budget_path, 'hiwd company test ops@example.invalid',
                                      transport=transport, clock=clock, directory_snapshot=snapshot, public_window=window)
            app = PublicWeb(Reader(build(), Store(root / 'published.sqlite'), research),
                            ('company.hiwd.com',), research=research)
            status, found = self.response_app(app, '/api/search', query={'q': 'ZZQQ'})
            self.assertEqual(status, 200)
            self.assertEqual(found['scope'], 'sec_directory')
            self.assertFalse(found['candidates'][0]['has_reviewed_snapshot'])
            self.assertTrue(found['candidates'][0]['research_available'])
            self.assertEqual(research.submit('0000001002')['reason'], 'outside_public_research_scope')

            payload = json.dumps({'cik': CIK, 'accession': ACC}).encode()
            status, task = self.response_app(app, '/api/research', method='POST', body=payload)
            self.assertEqual((status, task['status']), (202, 'pending'))
            result = research.tasks[CIK].result(timeout=10)
            self.assertEqual(result['verification'], 'financials_verified')
            self.assertEqual(result['acquisition_plan']['annual_target'], 3)
            self.assertEqual(result['acquisition_plan']['interim_target'], 4)
            calls_after_research = list(transport.calls)
            self.assertNotIn(DIRECTORY_URL, calls_after_research)
            with research.ledger.connection() as db:
                spent = db.execute('SELECT tasks, requests FROM spend').fetchall()
            self.assertEqual(spent, [(1, 3)])

            status, found = self.response_app(app, '/api/search', query={'q': 'ZZQQ'})
            self.assertEqual((status, found['candidates'][0]['has_reviewed_snapshot']), (200, True))
            status, default_report = self.response_app(app, '/api/reader', query={'cik': CIK})
            self.assertEqual(status, 200)
            self.assertEqual(default_report['document']['accession'], ACC)
            self.assertTrue(default_report['rows'])
            status, reports = self.response_app(app, '/api/reports', query={'cik': CIK})
            self.assertEqual(status, 200)
            self.assertEqual(reports['reports'][0]['accession'], ACC)
            self.assertEqual(research.availability(CIK), 'public_research_task_consumed')
            self.assertEqual(research.submit(CIK, ACC)['reason'], 'public_research_task_consumed')

            # A valid, unapproved payload in the same database must stay private.
            private = next(row for row in build()['reports'] if row['issuer']['cik'] == '0000796343')
            private_cik = private['issuer']['cik']
            private_acc = private['document']['accession']
            research.store.put(private)
            # Build this test's active seed without that issuer; the dynamic copy remains private.
            artifact = build()
            artifact['issuers'] = [row for row in artifact['issuers'] if row['cik'] != private_cik]
            artifact['reports'] = [row for row in artifact['reports'] if row['issuer']['cik'] != private_cik]
            artifact_path = root / 'artifact.json'
            artifact_path.write_text(json.dumps(artifact))

            # Simulate a stop after the immutable verified report is committed but
            # before its optional research-summary cache is written.
            with research.cache.connect() as db:
                db.execute('DELETE FROM research WHERE cik=?', (CIK,))
            research.close()
            version = default_report['document']['original_sha256']
            env = {'HIWD_PUBLIC_DATA': str(root), 'HIWD_PUBLICATION': str(artifact_path),
                   'HIWD_FLY_PROXY': '0', 'HIWD_PUBLIC_HOSTS': 'company.hiwd.com',
                   'HIWD_PUBLIC_RESEARCH_ENABLED': '0'}
            with patch.dict(os.environ, env), patch('hiwd_company.public_web.BudgetedSEC') as client:
                # No directory file or research summary is present after restart.
                off = create_app()
                for query in ('ZZQQ', 'Previously Unknown Inc'):
                    status, found = self.response_app(off, '/api/search', query={'q': query})
                    self.assertEqual((status, found['candidates'][0]['cik']), (200, CIK))
                    self.assertTrue(found['candidates'][0]['has_reviewed_snapshot'])
                self.assertEqual(self.response_app(off, '/api/reports', query={'cik': CIK})[1]['reports'][0]['accession'], ACC)
                self.assertEqual(self.response_app(off, '/api/reader', query={'cik': CIK})[1], default_report)
                self.assertEqual(self.response_app(off, '/api/reader',
                                                  query={'cik': CIK, 'accession': ACC, 'version': version}),
                                 (200, default_report))
                self.assertEqual(self.response_app(off, '/api/reader',
                                                  query={'cik': CIK, 'accession': ACC, 'version': '0' * 64})[0], 404)
                self.assertEqual(self.response_app(off, '/api/reader',
                                                  query={'cik': private_cik, 'accession': private_acc})[0], 404)
                self.assertEqual(self.response_app(off, '/api/reports', query={'cik': private_cik})[1]['reports'], [])
                self.assertEqual(self.response_app(off, '/api/search', query={'q': 'ADBE'})[1]['candidates'], [])
                self.assertEqual(self.response_app(off, '/api/research', query={'cik': CIK})[0], 404)
                self.assertEqual(self.response_app(off, '/api/research', method='POST', body=payload)[0], 404)
                client.assert_not_called()
            with research.ledger.connection() as db:
                self.assertEqual(db.execute('SELECT tasks, requests FROM spend').fetchall(), spent)
            self.assertEqual(transport.calls, calls_after_research)

            # Editing even a structurally valid approved payload breaks its publication binding.
            modified = copy.deepcopy(research.store.public_reports(CIK)[0])
            modified['document']['label'] = 'altered after approval'
            with research.store.connect() as db:
                db.execute('UPDATE report_versions SET payload=? WHERE cik=? AND accession=?',
                           (json.dumps(modified), CIK, ACC))
            with patch.dict(os.environ, env):
                restarted = create_app()
                self.assertEqual(self.response_app(restarted, '/api/reports', query={'cik': CIK})[1]['reports'], [])

    def test_research_storage_and_interrupted_reservation_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path, budget = root / 'sources.sqlite', root / 'budget.sqlite'
            research = PublicResearch(path, budget, 'hiwd company test ops@example.invalid')
            research.ledger.reserve(cik=CIK, public=True)
            research.close()
            resumed = PublicResearch(path, budget, 'hiwd company test ops@example.invalid')
            self.addCleanup(resumed.close)
            self.assertIn(CIK, resumed.recovered_ciks)
            resumed.ledger.reserve(cik=CIK, public=True)
            resumed.ledger.failed(CIK)
            app = PublicWeb(Reader(build(), Store(root / 'published.sqlite'), resumed),
                            ('company.hiwd.com',), research=resumed)
            use = app.storage_usage()
            limits = use['limits_bytes']
            self.assertLessEqual(use['source_cache_bytes'], limits['source_cache_db'])
            self.assertLessEqual(use['report_store_bytes'], limits['verified_report_store'])
            self.assertLessEqual(use['budget_bytes'], limits['budget_db'])
            self.assertLessEqual(use['published_seed_db_bytes'], limits['published_seed_db'])
            self.assertEqual(use['configured_main_database_page_limits_sum_bytes'],
                             sum(limits[key] for key in ('source_cache_db', 'verified_report_store',
                                                         'budget_db', 'published_seed_db')))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'production parser isolation requires Linux')
    def test_supervised_public_worker_reuses_offline_directory_and_commits_under_process_isolation(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            cache_path, budget_path = root / 'sources.sqlite', root / 'budget.sqlite'
            cache = Cache(cache_path)
            snapshot_path = root / 'sec-directory.snapshot.json'
            observed = datetime.now(timezone.utc).isoformat()
            transport = self.offline_transport()
            archive = f"https://www.sec.gov/Archives/edgar/data/{int(CIK)}/{ACC.replace('-', '')}/{FILING['primaryDocument']}"
            urls = (DIRECTORY_URL, f'https://data.sec.gov/submissions/CIK{CIK}.json',
                    f'https://data.sec.gov/api/xbrl/companyfacts/CIK{CIK}.json', archive)
            for url in urls:
                response = transport.open(Request(url), 1)
                raw = response.read()
                receipt = {'url': url, 'observed_at': observed, 'server_date': response.headers['Date'],
                           'sha256': sha256(raw).hexdigest(), 'bytes': len(raw), 'status': 'ok',
                           'http_status': 200, 'mime': response.headers['Content-Type']}
                cache.remember(raw, receipt)
                if url == DIRECTORY_URL:
                    export_snapshot(cache_path, receipt['sha256'], snapshot_path)
            snapshot, error = load(snapshot_path)
            self.assertIsNone(error)
            with cache.connect() as db:
                db.execute('DELETE FROM source_cache WHERE url=?', (DIRECTORY_URL,))
            window = self.window(datetime.now(timezone.utc), accession=None)
            research = PublicResearch(cache_path, budget_path, 'hiwd company test ops@example.invalid',
                                      directory_snapshot=snapshot, worker_snapshot_path=snapshot_path, public_window=window)
            self.addCleanup(research.close)
            app = PublicWeb(Reader(build(), Store(root / 'published.sqlite'), research),
                            ('company.hiwd.com',), research=research)
            # Admit below the shared cap and exhaust it before the child starts.
            # A regression that tries any upstream request is then blocked by SQLite before transport.
            research.ledger.reserve(cik=CIK, public=True, public_window=window)
            from hiwd_company.maintenance import REQUESTS_PER_DAY
            for _ in range(REQUESTS_PER_DAY):
                research.ledger.reserve()
            self.assertEqual(self.response_app(app, '/api/search', query={'q': 'ZZQQ'})[1]['scope'],
                             'sec_directory')
            self.assertEqual(research.submit('0000009999')['reason'], 'outside_public_research_scope')
            result = research._run_budgeted(CIK, None)
            self.assertEqual(result.get('verification'), 'financials_verified', result)
            self.assertFalse(research.ledger.active(CIK))
            self.assertEqual(self.response_app(app, '/api/reader', query={'cik': CIK})[0], 200)
            self.assertEqual(research.submit(CIK)['reason'], 'public_research_task_consumed')
            with research.ledger.connection() as db:
                self.assertEqual(db.execute('SELECT tasks, requests FROM spend').fetchone(),
                                 (1, REQUESTS_PER_DAY))

    def test_per_task_budget_stops_before_fifth_transport_or_ledger_charge(self):
        with tempfile.TemporaryDirectory() as root, patch('hiwd_company.sec.time.sleep'):
            ledger = Ledger(Path(root) / 'budget.sqlite')
            transport = self.offline_transport()
            client = BudgetedSEC('hiwd company test ops@example.invalid', ledger, transport=transport,
                                 task_request_limit=UPSTREAM_REQUESTS)
            for _ in range(UPSTREAM_REQUESTS):
                self.assertEqual(client.get(DIRECTORY_URL).status, 'ok')
            self.assertEqual(client.get(DIRECTORY_URL).status, 'task_request_budget')
            self.assertEqual(len(transport.calls), UPSTREAM_REQUESTS)
            with ledger.connection() as db:
                self.assertEqual(db.execute('SELECT requests FROM spend').fetchone()[0], UPSTREAM_REQUESTS)

    def test_deadline_drops_late_responses_and_client_can_be_reused(self):
        class Clock:
            value = 10.0
            def __call__(self): return self.value

        clock = Clock()
        transport = self.offline_transport()
        # The offline transport consumes simulated time inside the open call.
        original_open = transport.open
        def slow_open(request, timeout):
            clock.value += 6
            return original_open(request, timeout)
        transport.open = slow_open
        with tempfile.TemporaryDirectory() as root:
            ledger = Ledger(Path(root) / 'budget.sqlite')
            client = BudgetedSEC('hiwd company test ops@example.invalid', ledger,
                                 transport=transport, clock=clock)
            client.set_deadline(clock.value + 5)
            late = client.get(DIRECTORY_URL)
            self.assertEqual(late.status, 'task_deadline')
            self.assertFalse(late.body)
            calls = len(transport.calls)
            with ledger.connection() as db:
                spent = db.execute('SELECT requests FROM spend').fetchone()[0]
            client.set_deadline(clock.value - 1)
            self.assertEqual(client.get(DIRECTORY_URL).status, 'task_deadline')
            self.assertEqual(len(transport.calls), calls)
            with ledger.connection() as db:
                self.assertEqual(db.execute('SELECT requests FROM spend').fetchone()[0], spent)
            client.set_deadline(None)
            fresh = client.get(DIRECTORY_URL)
            self.assertEqual(fresh.status, 'ok')

    def test_task_failure_clears_deadline_and_active_reservation(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            research = PublicResearch(root / 'sec.sqlite', root / 'budget.sqlite',
                                      'hiwd company test ops@example.invalid', transport=self.offline_transport(),
                                      clock=lambda: datetime.fromisoformat(STAMP), deadline_clock=lambda: 100.0)
            research.ledger.reserve(cik=CIK, public=True)
            try:
                with patch('hiwd_company.discovery.Research.run', side_effect=RuntimeError('interrupted')):
                    with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                        research._run_budgeted(CIK, None)
                self.assertIsNone(research.source.client.deadline)
                self.assertFalse(research.ledger.active(CIK))
            finally:
                research.close()

    def test_published_seed_isolated_across_release_replace_delete_and_rollback(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            artifact_a = build()
            apple_cik = '0000320193'
            old_accession = '0000320193-24-000123'
            current_accession = '0000320193-26-000026'
            blob_a = json.dumps(artifact_a).encode()
            artifact_path = root / 'publication.json'
            artifact_path.write_bytes(blob_a)
            env = {'HIWD_PUBLIC_DATA': str(root), 'HIWD_PUBLICATION': str(artifact_path),
                   'HIWD_FLY_PROXY': '0', 'HIWD_PUBLIC_HOSTS': 'company.hiwd.com',
                   'HIWD_PUBLIC_RESEARCH_ENABLED': '0'}
            with patch.dict(os.environ, env):
                app_a = create_app()
                reader_a = app_a.reader
            self.assertIn(old_accession, {row['accession'] for row in reader_a.store.reports(apple_cik)})
            self.assertNotEqual(reader_a.store.read(apple_cik, current_accession)['document'].get('label'),
                                'release B test variant')

            # Same logical/version identity with a changed release payload must
            # not conflict with the previous immutable seed; removed rows must
            # not leak into this release's allowlist.
            artifact_b = copy.deepcopy(artifact_a)
            artifact_b['reports'] = [row for row in artifact_b['reports']
                                     if row['document']['accession'] != old_accession]
            target = next(row for row in artifact_b['reports']
                          if row['document']['accession'] == current_accession)
            target['document']['label'] = 'release B test variant'
            blob_b = json.dumps(artifact_b).encode()
            (root / 'published-legacy.sqlite').write_bytes(b'legacy release database')
            artifact_path.write_bytes(blob_b)
            with patch.dict(os.environ, env):
                app_b = create_app()
                reader_b = app_b.reader
            b_reports = {row['accession']: row for row in reader_b.store.reports(apple_cik)}
            self.assertNotIn(old_accession, b_reports)
            self.assertEqual(reader_b.store.read(apple_cik, current_accession)['document']['label'],
                             'release B test variant')
            self.assertFalse((root / 'published-legacy.sqlite').exists())
            self.assertFalse((root / 'published.sqlite.building').exists())

            published_path = root / 'published.sqlite'
            previous_bytes = published_path.read_bytes()
            artifact_path.write_bytes(b'{not valid json')
            with self.assertRaises(ValueError):
                with patch.dict(os.environ, env):
                    create_app()
            self.assertEqual(published_path.read_bytes(), previous_bytes)

            artifact_path.write_bytes(blob_a)
            real_reader = Reader
            def fail_after_staged_write(catalogue, store, research=None):
                real_reader(catalogue, store, research)
                raise RuntimeError('injected_release_validation_failure')
            with self.assertRaisesRegex(RuntimeError, 'injected_release_validation_failure'):
                with patch('hiwd_company.public_web.Reader', side_effect=fail_after_staged_write):
                    with patch.dict(os.environ, env):
                        create_app()
            self.assertEqual(published_path.read_bytes(), previous_bytes)
            self.assertFalse((root / 'published.sqlite.building').exists())

            with patch.dict(os.environ, env):
                app_a_again = create_app()
                reader_a_again = app_a_again.reader
            a_again = {row['accession']: row for row in reader_a_again.store.reports(apple_cik)}
            self.assertIn(old_accession, a_again)
            self.assertNotEqual(reader_a_again.store.read(apple_cik, current_accession)['document'].get('label'),
                                'release B test variant')
            self.assertEqual([p.name for p in root.glob('published*.sqlite')], ['published.sqlite'])

    def test_active_release_version_wins_all_reads_and_research_reuse_then_rolls_back(self):
        accession = '0000796343-26-000156'
        cik = '0000796343'
        original_sha, dynamic_sha, release_b_sha = '2e8dcc782c34e0b6ce8b194738ffe111706c05acf4877b7ee48fae2d732ae537', 'f' * 64, 'b' * 64

        def variant(catalogue, digest, label):
            target = next(row for row in catalogue['reports'] if row['document']['accession'] == accession)
            target['document']['original_sha256'] = digest
            target['document']['label'] = label
            for fact in target['facts']:
                fact['original_sha256'] = digest
            return target

        class NoNetwork:
            def __init__(self): self.calls = []
            def open(self, request, timeout):
                self.calls.append(request.full_url)
                raise AssertionError('verified report reads must not access SEC')

        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            transport = NoNetwork()
            research = PublicResearch(root / 'sec.sqlite', root / 'budget.sqlite',
                                      'hiwd company test ops@example.invalid', transport=transport)
            try:
                artifact_a = build()
                seed_a = next(row for row in artifact_a['reports'] if row['document']['accession'] == accession)
                self.assertEqual(seed_a['document']['original_sha256'], original_sha)
                _release_reader(root / 'release', json.dumps(artifact_a).encode(), research)
                conflicting_dynamic = copy.deepcopy(seed_a)
                conflicting_dynamic['document']['original_sha256'] = dynamic_sha
                conflicting_dynamic['document']['label'] = 'unapproved dynamic version'
                for fact in conflicting_dynamic['facts']:
                    fact['original_sha256'] = dynamic_sha
                grant = PublicWindow('fixture-conflict', 'a' * 40, cik, accession, 1, 2)
                research.store.put(conflicting_dynamic, public_window=grant)

                local_store = Store(root / 'local-reader.sqlite')
                for local_seed in artifact_a['reports']:
                    local_store.put(local_seed, seed=True)
                local_handler = handler_for(local_store, research)
                local = object.__new__(local_handler)
                local.respond = lambda status, payload: (status, payload)
                status, local_default = local.api(SimpleNamespace(path='/api/reader', query=''))
                self.assertEqual(status, 200, local_default)
                self.assertEqual((status, local_default['issuer']['cik']), (200, '0000320193'))
                status, local_seed_read = local.api(SimpleNamespace(path='/api/reader', query=f'cik={cik}'))
                self.assertEqual((status, local_seed_read['document']['original_sha256']), (200, original_sha))
                status, local_explicit = local.api(SimpleNamespace(path='/api/reader', query=
                                                                    f'cik={cik}&accession={accession}'))
                self.assertEqual((status, local_explicit['document']['original_sha256']), (200, original_sha))
                status, local_mismatch = local.api(SimpleNamespace(path='/api/reader', query=
                                                                     f'cik={cik}&accession={accession}&version={dynamic_sha}'))
                self.assertEqual(status, 404)

                def app_for(reader):
                    return PublicWeb(reader, ('company.hiwd.com',), research=research)
                app_a = app_for(_release_reader(root / 'release-a', json.dumps(artifact_a).encode(), research))
                status, reports = self.response_app(app_a, '/api/reports', query={'cik': cik})
                row = next(row for row in reports['reports'] if row['accession'] == accession)
                self.assertEqual((status, row['sha256']), (200, original_sha))
                status, default = self.response_app(app_a, '/api/reader', query={'cik': cik})
                self.assertEqual((status, default['document']['original_sha256']), (200, original_sha))
                status, explicit = self.response_app(app_a, '/api/reader', query={'cik': cik, 'accession': accession})
                self.assertEqual((status, explicit['document']['original_sha256']), (200, original_sha))
                status, exact_seed = self.response_app(app_a, '/api/reader', query={'cik': cik, 'accession': accession,
                                                                                     'version': original_sha})
                self.assertEqual((status, exact_seed['document']['original_sha256']), (200, original_sha))
                self.assertEqual(self.response_app(app_a, '/api/reader', query={'cik': cik, 'accession': accession,
                                                                                  'version': dynamic_sha})[0], 404)
                self.assertEqual(research.submit(cik, accession),
                                 {'status': 'already_verified', 'accession': accession, 'cik': cik})

                record = {**Store.report_record(seed_a), 'original_url': seed_a['document']['original_url'],
                          'is_amendment': False}
                reuse_result = {'report': {}, 'receipts': {}}
                research.materialize(seed_a['issuer'], seed_a['document'], record, reuse_result,
                                     [Store.report_record(seed_a)])
                self.assertTrue(reuse_result['report']['reused'])
                self.assertEqual(reuse_result['verification'], 'financials_verified')
                self.assertEqual(transport.calls, [])

                artifact_b = build()
                seed_b = variant(artifact_b, release_b_sha, 'release B approved version')
                app_b = app_for(_release_reader(root / 'release-b', json.dumps(artifact_b).encode(), research))
                status, reports_b = self.response_app(app_b, '/api/reports', query={'cik': cik})
                row_b = next(row for row in reports_b['reports'] if row['accession'] == accession)
                self.assertEqual((status, row_b['sha256']), (200, release_b_sha))
                status, default_b = self.response_app(app_b, '/api/reader', query={'cik': cik})
                self.assertEqual((status, default_b['document']['label']), (200, seed_b['document']['label']))
                status, explicit_b = self.response_app(app_b, '/api/reader', query={'cik': cik, 'accession': accession})
                self.assertEqual((status, explicit_b['document']['original_sha256']), (200, release_b_sha))

                app_rollback = app_for(_release_reader(root / 'release-rollback', json.dumps(build()).encode(), research))
                status, rolled_back = self.response_app(app_rollback, '/api/reader', query={'cik': cik,
                                                                                            'accession': accession})
                self.assertEqual((status, rolled_back['document']['original_sha256']), (200, original_sha))
                self.assertEqual(self.response_app(app_rollback, '/api/reader', query={'cik': cik,
                                                                                       'accession': accession,
                                                                                       'version': release_b_sha})[0], 404)
                self.assertEqual(transport.calls, [])
            finally:
                research.close()

    def test_budget_exhaustion_and_denial_degrade_without_a_public_500(self):
        for denied_status in (403, 429):
            with self.subTest(denied_status=denied_status), tempfile.TemporaryDirectory() as root:
                clock = lambda: datetime.fromisoformat(STAMP)
                transport = self.offline_transport(directory_status=denied_status)
                research = PublicResearch(Path(root) / 'sec.sqlite', Path(root) / 'budget.sqlite',
                                          'hiwd company test ops@example.invalid', transport=transport, clock=clock)
                app = PublicWeb(Reader(build(), Store(Path(root) / 'published.sqlite'), research),
                                ('company.hiwd.com',), research=research)
                status, result = self.response_app(app, '/api/search', query={'q': 'ZZQQ'})
                self.assertEqual(status, 200)
                self.assertEqual(result['status'], 'source_unavailable')
                self.assertEqual(len(transport.calls), 1)
                status, again = self.response_app(app, '/api/search', query={'q': 'ZZQQ'})
                self.assertEqual(status, 200)
                self.assertEqual(again['status'], 'source_unavailable')
                self.assertEqual(len(transport.calls), 1)
                self.assertTrue(research.ledger.stopped())
                research.close()

        with tempfile.TemporaryDirectory() as root:
            clock = lambda: datetime.fromisoformat(STAMP)
            transport = self.offline_transport()
            budget_path = Path(root) / 'budget.sqlite'
            ledger = Ledger(budget_path, clock)
            for _ in range(16):
                ledger.reserve()
            research = PublicResearch(Path(root) / 'sec.sqlite', budget_path,
                                      'hiwd company test ops@example.invalid', transport=transport, clock=clock)
            app = PublicWeb(Reader(build(), Store(Path(root) / 'published.sqlite'), research),
                            ('company.hiwd.com',), research=research)
            status, result = self.response_app(app, '/api/search', query={'q': 'ZZQQ'})
            self.assertEqual(status, 200)
            self.assertEqual(result['status'], 'source_unavailable')
            self.assertEqual(transport.calls, [])
            research.close()

    def test_stale_directory_is_served_during_sec_backoff_without_repeated_calls(self):
        with tempfile.TemporaryDirectory() as root, patch('hiwd_company.sec.time.sleep'):
            current = [datetime.fromisoformat(STAMP)]
            clock = lambda: current[0]
            transport = self.offline_transport()
            research = PublicResearch(Path(root) / 'sec.sqlite', Path(root) / 'budget.sqlite',
                                      'hiwd company test ops@example.invalid', transport=transport, clock=clock)
            app = PublicWeb(Reader(build(), Store(Path(root) / 'published.sqlite'), research),
                            ('company.hiwd.com',), research=research)
            status, result = self.response_app(app, '/api/search', query={'q': 'ZZQQ'})
            self.assertEqual((status, result['status']), (200, 'ok'))
            initial_calls = len(transport.calls)
            current[0] += timedelta(days=2)
            transport.directory_status = 403
            status, stale = self.response_app(app, '/api/search', query={'q': 'ZZQQ'})
            self.assertEqual((status, stale['status']), (200, 'ok'))
            self.assertEqual(stale['directory']['cache'], 'stale')
            self.assertEqual(stale['directory']['refresh_status'], 'authorization_blocked')
            self.assertEqual(len(transport.calls), initial_calls + 1)
            status, still_stale = self.response_app(app, '/api/search', query={'q': 'ZZQQ'})
            self.assertEqual((status, still_stale['directory']['cache']), (200, 'stale'))
            self.assertEqual(len(transport.calls), initial_calls + 1)
            research.close()

    def test_source_cache_evicts_old_bodies_and_obeys_sqlite_file_cap(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'bounded.sqlite'
            cache = Cache(path, max_db_bytes=64 * 1024, max_cache_bytes=24 * 1024)
            payload = b'x' * (18 * 1024)
            for index in range(3):
                url = f'https://data.sec.gov/submissions/test-{index}.json'
                receipt = {'url': url, 'observed_at': STAMP, 'sha256': sha256(payload).hexdigest()}
                self.assertTrue(cache.remember(payload, receipt))
            self.assertIsNone(cache.raw('https://data.sec.gov/submissions/test-0.json'))
            self.assertIsNotNone(cache.raw('https://data.sec.gov/submissions/test-2.json'))
            self.assertLessEqual(cache.storage_bytes(), 64 * 1024)
            self.assertFalse(cache.remember(b'x' * (25 * 1024), {
                'url': 'https://data.sec.gov/submissions/oversize.json', 'observed_at': STAMP,
                'sha256': '0' * 64}))
            self.assertLessEqual(cache.storage_bytes(), 64 * 1024)


class DiscoveryTests(unittest.TestCase):
    def test_directory_ambiguity_and_unknown(self):
        catalog = directory(DIRECTORY)
        self.assertEqual(query_directory(catalog, 'zzqq')[0]['cik'], CIK)
        self.assertEqual(len(query_directory(catalog, 'Unknown Placeholder')), 2)
        self.assertEqual(query_directory(catalog, 'NONEXISTENT'), [])

    def test_official_search_preserves_local_reviewed_report_access(self):
        with tempfile.TemporaryDirectory() as root:
            reports = Path(__file__).resolve().parents[1] / 'data/reports'
            accession = '0001046179-26-000801'
            tsm = json.loads((reports / (accession + '.json')).read_bytes())
            cik = tsm['issuer']['cik']
            store = Store(Path(root) / 'reader.sqlite')
            store.put(tsm)
            research = Research(Path(root) / 'sec.sqlite', clock=lambda: datetime.fromisoformat(STAMP))
            rows = DIRECTORY['data'] + [[int(cik), 'TAIWAN SEMICONDUCTOR MANUFACTURING CO LTD', 'TSM', 'NYSE']]
            raw = json.dumps({**DIRECTORY, 'data': rows}).encode()
            research.cache.remember(raw, {'url': DIRECTORY_URL, 'observed_at': STAMP, 'sha256': sha256(raw).hexdigest()})
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler_for(store, research))
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def get(path):
                con = HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                try:
                    con.request('GET', path)
                    response = con.getresponse()
                    self.assertEqual(response.status, 200)
                    return json.loads(response.read())
                finally:
                    con.close()

            try:
                matches = get('/api/search?q=TSM')
                self.assertEqual(matches['scope'], 'sec_directory')
                self.assertTrue(matches['candidates'][0]['has_reviewed_snapshot'])
                unknown = get('/api/search?q=ZZQQ')['candidates'][0]
                self.assertFalse(unknown['has_reviewed_snapshot'])
                restored = get(f'/api/reader?cik={cik}&accession={accession}')
                self.assertEqual(restored['document']['form'], '6-K')
                self.assertEqual(restored['rows'], [])
                self.assertEqual(research.source.attempts, [])
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                research.close()

    def test_archive_disagreement_does_not_poison_independent_event_window(self):
        page_name = 'CIK0000001001-submissions-001.json'
        page = {'name': page_name, 'filingFrom': '2025-07-01', 'filingTo': '2025-08-02', 'filingCount': 1}
        first = dict(FILING, accessionNumber='0000001001-25-000001', filingDate='2025-08-03',
                     reportDate='2025-06-30', form='10-Q')
        recent = [dict(FILING), dict(FILING, accessionNumber='0000001001-26-000003', form='8-K/A',
                                     filingDate='2026-11-15', reportDate='2026-11-12', items='2.02,9.01'),
                  dict(FILING, accessionNumber='0000001001-26-000004', form='6-K',
                       filingDate='2026-10-10', reportDate='2026-10-11'),
                  dict(FILING, accessionNumber='0000001001-25-000010', form='3', filingDate='2025-08-04',
                       reportDate='2025-08-04')]
        index = {'cik': CIK, 'filings': {'recent': arrays(*recent), 'files': [page]}}
        calls = []
        window = collect_window(index, CIK, '2026-11-27', '2025-07-01',
                                lambda name: calls.append(name) or arrays(first))
        self.assertEqual(calls, [page_name])
        self.assertFalse(window['complete'])
        self.assertEqual(window['rejected_pages'][0]['actual_to'], '2025-08-03')
        events = announcement_window(window, CIK)
        self.assertEqual((events['start'], events['state']), ('2026-08-30', 'observed'))
        self.assertTrue(events['entries'][0]['is_amendment'])
        self.assertEqual(events['entries'][0]['items'][0]['code'], '2.02')
        self.assertEqual(events['entries'][1]['form'], '6-K')

    def test_coverage_uses_exact_readable_versions_and_separates_conflicts(self):
        rows = [{'accession': 'a', 'form': '10-K', 'report_end': '2026-09-30'},
                {'accession': 'b', 'form': '10-Q', 'report_end': '2026-06-30'},
                {'accession': 'c', 'form': '10-Q', 'report_end': '2026-03-31'},
                {'accession': 'd', 'form': '20-F', 'report_end': '2025-09-30'},
                {'accession': 'e', 'form': '10-Q', 'report_end': '2025-06-30'}]
        readable = [dict(rows[0], status='financials_verified'), dict(rows[1], status='document_verified'),
                    {'accession': 'old', 'form': '10-Q', 'report_end': '2026-03-31', 'status': 'financials_verified'}]
        old_plan = {'target_accessions': [row['accession'] for row in rows], 'pending_accessions': ['a', 'b']}
        plan = reconcile_coverage(old_plan, rows, readable, {'requested_accession': 'e', 'status': 'rejected'})
        self.assertEqual(plan['verified_accessions'], ['a'])
        self.assertEqual(plan['document_only_accessions'], ['b'])
        self.assertEqual(plan['review_pending_accessions'], ['c'])
        self.assertEqual(plan['unsupported_accessions'], ['d'])
        self.assertEqual(plan['failed_accessions'], ['e'])
        self.assertEqual(plan['pending_accessions'], [])
        self.assertEqual(old_plan['pending_accessions'], ['a', 'b'])

    def test_history_boundary_does_not_skip_tied_or_newer_periods(self):
        from datetime import date
        periods = [('10-K', '2026-09-30'), ('10-K', '2025-09-30'), ('10-K', '2024-09-30'),
                   ('10-Q', '2026-06-30'), ('10-Q', '2026-03-31'), ('10-Q', '2025-12-31'),
                   ('10-Q', '2025-06-30'), ('10-K/A', '2026-09-30')]
        rows = [{'form': form, 'reportDate': end, 'filingDate': end} for form, end in periods]
        cutoff = date(2026, 11, 27)
        self.assertFalse(history_targets_satisfied(rows, date(2024, 9, 30), cutoff))
        self.assertFalse(history_targets_satisfied(rows, date(2024, 10, 1), cutoff))
        self.assertTrue(history_targets_satisfied(rows, date(2024, 9, 29), cutoff))
        self.assertFalse(history_targets_satisfied(rows[:-2], date(2020, 1, 1), cutoff))

    def test_rejected_manifest_page_does_not_poison_newer_or_unsearched_cache(self):
        name = f'CIK{CIK}-submissions-001.json'
        url = f'https://data.sec.gov/submissions/{name}'
        row = dict(FILING, accessionNumber=f'{CIK}-25-000001', filingDate='2025-08-03',
                   reportDate='2025-06-30', form='10-Q')
        payload = json.dumps(arrays(row)).encode()
        index = {'cik': CIK, 'filings': {'recent': arrays(FILING), 'files': [
            {'name': name, 'filingFrom': '2025-08-01', 'filingTo': '2025-08-02', 'filingCount': 1}]}}
        with tempfile.TemporaryDirectory() as tmp:
            cache = Cache(Path(tmp) / 'cache.sqlite', clock=lambda: datetime.fromisoformat(STAMP))
            cache.remember(payload, {'url': url, 'observed_at': STAMP, 'sha256': sha256(payload).hexdigest()})
            rejected = []
            def reject(filename, reason):
                rejected.append((filename, reason))
                cache.reject_cached_page(url, sha256(payload).hexdigest(), reason)
            skipped = collect_window(index, CIK, '2026-11-27', '2025-08-01',
                                     lambda _: json.loads(cache.raw(url)[0]), enough=lambda *_: True,
                                     reject_page=reject)
            self.assertEqual(skipped['unsearched_pages'], [name])
            self.assertEqual(rejected, [])
            self.assertIsNotNone(cache.raw(url))
            result = collect_window(index, CIK, '2026-11-27', '2025-08-01',
                                    lambda _: json.loads(cache.raw(url)[0]), reject_page=reject)
            self.assertEqual(result['missing_pages'], [name])
            self.assertEqual(rejected[0][1], 'submissions_page_receipt_mismatch')
            self.assertIsNone(cache.raw(url))
            self.assertIsNotNone(cache.failure(url))
            newer = b'new response'
            cache.remember(newer, {'url': url, 'observed_at': STAMP, 'sha256': sha256(newer).hexdigest()})
            cache.reject_cached_page(url, sha256(payload).hexdigest(), 'old response')
            self.assertEqual(cache.raw(url)[0], newer)
            self.assertIsNone(cache.failure(url))
            cache.mark_failure(url, 'rate_limited', delay=timedelta(days=1))
            cache.reject_cached_page(url, sha256(newer).hexdigest(), 'invalid')
            self.assertEqual(cache.failure(url)['status'], 'rate_limited')
            self.assertIsNone(cache.raw(url))

    def test_revision_remains_distinct_and_precedes_original(self):
        amended = dict(FILING, accessionNumber='0000001001-26-000005', form='10-K/A',
                       filingDate='2026-11-10')
        history, _ = periodic_filings({'rows': [FILING, amended]}, CIK)
        self.assertEqual(history[0]['accession'], amended['accessionNumber'])
        self.assertEqual(history[0]['base_accession'], ACC)

    def test_catalog_cached_and_expired_catalog_degrades_with_source_reason(self):
        class Client:
            status = 'ok'
            calls = 0
            def get(self, url, kind):
                self.calls += 1
                return SourceResult(self.status, json.dumps(DIRECTORY).encode() if self.status == 'ok' else b'',
                                    200 if self.status == 'ok' else 403, 'application/json')
        with tempfile.TemporaryDirectory() as root:
            cache = Cache(Path(root) / 'test.sqlite')
            elapsed = [datetime.fromisoformat(STAMP)]
            client = Client()
            source = Source(cache, client, lambda: elapsed[0])
            source.fetch(DIRECTORY_URL, ttl=timedelta(days=1))
            self.assertEqual(source.fetch(DIRECTORY_URL, ttl=timedelta(days=1))[1]['cache'], 'fresh')
            self.assertEqual(client.calls, 1)
            elapsed[0] += timedelta(days=2)
            client.status = 'authorization_blocked'
            self.assertEqual(source.fetch(DIRECTORY_URL, stale=True)[1]['refresh_status'], 'authorization_blocked')
            with self.assertRaisesRegex(SourceUnavailable, 'authorization_blocked'):
                source.fetch(DIRECTORY_URL)

    def test_loopback_research_rejects_cross_origin_and_arbitrary_urls(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / 'data.sqlite')
            research = Research(Path(root) / 'sec.sqlite')
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler_for(store, research))
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                host = f'http://127.0.0.1:{server.server_port}'
                def post(origin, body):
                    con = HTTPConnection('127.0.0.1', server.server_port)
                    try:
                        con.request('POST', '/api/research', json.dumps(body),
                                    {'Origin': origin, 'Content-Type': 'application/json'})
                        response = con.getresponse()
                        response.read()
                        return response.status
                    finally:
                        con.close()
                self.assertEqual(post('https://external.invalid', {'cik': CIK}), 403)
                self.assertEqual(post(host, {'cik': CIK, 'url': 'https://external.invalid'}), 400)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                research.close()


class ForeignFilingOfflineTests(unittest.TestCase):
    """Synthetic XBRL exercises the foreign path without contacting SEC."""

    def foreign_inputs(self, basis='IFRS as issued by IASB'):
        html = financial_document().decode().replace('>10-K</ix:nonNumeric>', '>20-F</ix:nonNumeric>')
        html = html.replace('</ix:hidden>', '<ix:nonNumeric name="dei:AccountingStandardsUsed" '
                            'contextRef="year">' + basis + '</ix:nonNumeric></ix:hidden>')
        facts = companyfacts()
        filing = {**FILING, 'form': '20-F'}
        if basis == 'IFRS as issued by IASB':
            html = html.replace('us-gaap:', 'ifrs-full:').replace('ifrs-full:Revenues', 'ifrs-full:Revenue')
            html = html.replace('iso4217:USD', 'iso4217:TWD')
            tags = facts['facts'].pop('us-gaap')
            tags['Revenue'] = tags.pop('Revenues')
            facts['facts']['ifrs-full'] = tags
            for item in tags.values():
                item['units']['TWD'] = item['units'].pop('USD')
        for tags in facts['facts'].values():
            for item in tags.values():
                for points in item['units'].values():
                    for point in points:
                        point['form'] = '20-F'
        return filing, html.encode(), facts

    def run_foreign(self, filing, html, facts):
        from hiwd_company.parse_worker import parse_offline_20f_in_worker
        raw = json.dumps(facts).encode()
        return parse_offline_20f_in_worker(ISSUER, filing, html, raw, observed_at=STAMP,
                                          companyfacts_sha256=sha256(raw).hexdigest())

    def test_ifrs_20f_currency_units_sources_and_facts(self):
        filing, html, facts = self.foreign_inputs()
        result = validate_dataset(self.run_foreign(filing, html, facts))
        self.assertEqual(result['document']['accounting_standard'], 'IFRS_IASB')
        self.assertEqual(result['document']['currency'], 'TWD')
        self.assertEqual({row['metric'] for row in result['facts']}, {'revenue', 'assets'})
        for row in result['facts']:
            self.assertEqual((row['currency'], row['unit'], row['scale']), ('TWD', 'TWD', 6))
            self.assertEqual(row['original_sha256'], sha256(html).hexdigest())
            self.assertEqual(row['version'], ACC)

    def test_us_gaap_20f_is_separate(self):
        filing, html, facts = self.foreign_inputs('U.S. GAAP')
        result = validate_dataset(self.run_foreign(filing, html, facts))
        self.assertEqual(result['document']['accounting_standard'], 'US_GAAP')
        self.assertEqual(result['document']['currency'], 'USD')
        self.assertEqual(len(result['facts']), 2)

    def test_ambiguous_basis_and_other_form_fail_closed(self):
        filing, html, facts = self.foreign_inputs()
        ambiguous = html.replace(b'</ix:hidden>', b'<ix:nonNumeric name="dei:AccountingStandardsUsed" '
                                 b'contextRef="year">U.S. GAAP</ix:nonNumeric></ix:hidden>')
        with self.assertRaisesRegex(EvidenceError, 'unverified_foreign_accounting_basis'):
            self.run_foreign(filing, ambiguous, facts)
        with self.assertRaisesRegex(EvidenceError, 'unsupported_filing_form'):
            self.run_foreign({**filing, 'form': '6-K'}, html, facts)

    def test_public_parser_does_not_enable_20f(self):
        filing, html, facts = self.foreign_inputs()
        raw = json.dumps(facts).encode()
        with self.assertRaisesRegex(EvidenceError, 'unsupported_filing_form'):
            parse_in_worker(ISSUER, filing, html, raw, observed_at=STAMP,
                            companyfacts_sha256=sha256(raw).hexdigest())

    def test_wrong_crosscheck_suppresses_unverified_fact(self):
        filing, html, facts = self.foreign_inputs()
        facts['facts']['ifrs-full']['Revenue']['units']['TWD'][0]['val'] = 1
        result = self.run_foreign(filing, html, facts)
        self.assertEqual({row['metric'] for row in result['facts']}, {'assets'})
        self.assertEqual(result['metric_outcomes'][0]['status'], 'companyfacts_mismatch')

    def test_reviewed_6k_and_unreviewed_or_tampered_receipts(self):
        from hiwd_company.foreign_reports import reviewed_6k
        snapshot = Path('data/reports/0001046179-26-000801.json').read_bytes()
        receipt = json.loads(Path('data/reviewed-6k.json').read_bytes())
        result = reviewed_6k(snapshot, receipt)
        self.assertEqual(result['status'], 'reviewed_financial_attachment')
        self.assertTrue(result['counts_as_interim'])
        self.assertFalse(result['numeric_facts_verified'])
        self.assertEqual((result['currency'], result['accounting_standard']), ('TWD', 'IAS34_TAIWAN_FSC'))
        for bad in ({**receipt, 'classification': 'other_announcement'},
                    {**receipt, 'snapshot_sha256': '0' * 64},
                    {**receipt, 'attachment': {**receipt['attachment'], 'sha256': '0' * 64}}):
            self.assertFalse(reviewed_6k(snapshot, bad)['counts_as_interim'])
        self.assertFalse(reviewed_6k(snapshot + b' ', receipt)['counts_as_interim'])


class ReviewedSixKCoverageTests(unittest.TestCase):
    def test_only_reviewed_financial_attachments_count_and_periods_are_deduplicated(self):
        from hiwd_company.foreign_reports import reviewed_interim_coverage
        snapshot = Path('data/reports/0001046179-26-000801.json').read_bytes()
        receipt = json.loads(Path('data/reviewed-6k.json').read_bytes())
        unrelated = {**receipt, 'classification': 'other_announcement'}
        bad_attachment = {**receipt, 'attachment': {**receipt['attachment'], 'sha256': '0' * 64}}
        result = reviewed_interim_coverage([(snapshot, receipt), (snapshot, receipt),
                                            (snapshot, unrelated), (snapshot, bad_attachment)])
        self.assertEqual(result['document_verified_periods'], 1)
        self.assertEqual(result['financials_verified_periods'], 0)
        self.assertEqual(result['periods'][0]['report_end'], '2026-09-30')
        self.assertEqual(result['periods'][0]['status'], 'document_verified')
        self.assertEqual(result['periods'][0]['accessions'], ['0001046179-26-000801'])

    def test_no_reviewed_attachments_does_not_infer_interim_coverage(self):
        from hiwd_company.foreign_reports import reviewed_interim_coverage
        result = reviewed_interim_coverage([(b'ordinary 6-K disclosure', {})])
        self.assertEqual(result['document_verified_periods'], 0)
        self.assertEqual(result['financials_verified_periods'], 0)
