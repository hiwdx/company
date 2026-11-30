"""Regressions for amendment isolation, report retries and statement semantics."""
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from hiwd_company.discovery import Research, SourceUnavailable
from hiwd_company.domain import EvidenceError, comparable
from hiwd_company.market_navigation import market_issuers, navigation_url, search_market
from hiwd_company.semantics import row_meaning, statement_types
from hiwd_company.server import handler_for
from hiwd_company.store import Store
from test_on_demand import ACC, CIK, FILING, ISSUER, STAMP, arrays, extracted, financial_document


def amend(data, *, partial=False):
    payload = deepcopy(data)
    doc = payload['document']
    revised = '0000001001-26-000003'
    url = doc['original_url'].replace(ACC.replace('-', ''), revised.replace('-', ''))
    doc.update(accession=revised, form='10-K/A', is_amendment=True, published_on='2026-11-12',
               original_sha256='c'*64, original_url=url)
    for fact in payload['facts']:
        fact.update(version=revised, source_url=url, original_sha256='c'*64)
    if partial:
        payload['facts'] = payload['facts'][:1]
    return payload


class Amendments(unittest.TestCase):
    def test_partial_amendment_is_never_visible_as_verified_head(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / 'reports.sqlite')
            full = extracted()
            store.put(full)
            patch = amend(full, partial=True)
            doc = patch['document']
            with self.assertRaisesRegex(EvidenceError, 'amendment_requires_review'):
                store.put(patch, supersedes=(ACC, full['document']['original_sha256']))
            staged = store.stage_revision(patch)
            self.assertEqual(staged['impact']['missing'], ['assets:current'])
            self.assertIsNone(store.read(CIK, doc['accession']))
            self.assertEqual(len(store.read(CIK)['facts']), 2)
            with self.assertRaisesRegex(EvidenceError, 'partial_amendment_cannot_replace_baseline'):
                store.publish_revision(CIK, doc['accession'], doc['original_sha256'],
                                       {'note': 'Synthetic review cannot promote an incomplete amendment.'})
            self.assertEqual(store.read(CIK)['document']['accession'], ACC)

    def test_complete_amendment_requires_exact_review_before_promotion(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'reports.sqlite'
            store = Store(path)
            original = extracted()
            store.put(original)
            revised = amend(original)
            doc = revised['document']
            staged = store.stage_revision(revised)
            review = {'baseline': [ACC, original['document']['original_sha256']],
                      'amendment_sha256': doc['original_sha256'], 'impact': staged['impact'],
                      'note': 'Synthetic statement scope and positions independently reviewed.'}
            with self.assertRaisesRegex(EvidenceError, 'amendment_review_outdated'):
                store.publish_revision(CIK, doc['accession'], doc['original_sha256'], {**review, 'impact': {}})
            self.assertEqual(store.publish_revision(CIK, doc['accession'], doc['original_sha256'], review), 'published')
            self.assertEqual(Store(path).read(CIK)['document']['accession'], doc['accession'])
            self.assertEqual(store.read(CIK, *review['baseline'])['document']['accession'], ACC)

    def test_old_automatic_partial_head_is_quarantined_on_upgrade(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'reports.sqlite'
            store = Store(path)
            previous = extracted()
            previous['schema_version'] = 3
            store.put(previous)
            changed = amend(previous, partial=True)
            # Simulate a Phase 1C SQLite head before installing this migration.
            with store.connect() as conn:
                store._put(conn, changed, (ACC, previous['document']['original_sha256']))
            migrated = Store(path)
            self.assertEqual(migrated.read(CIK)['document']['accession'], ACC)
            self.assertEqual(migrated.reports(CIK)[0]['status'], 'needs_semantic_review')
            self.assertIsNone(migrated.read(CIK, changed['document']['accession']))

    def test_same_original_semantic_attestation_keeps_base_identity(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / 'reports.sqlite')
            new = extracted()
            old = deepcopy(new)
            old['schema_version'] = 3
            for f in old['facts']:
                f.pop('semantic')
            store.put(old)
            self.assertEqual(store.attest(new), 'attested')
            self.assertEqual(store.read(CIK)['schema_version'], 4)
            self.assertEqual(store.read(CIK)['document']['original_sha256'], old['document']['original_sha256'])


class PublicAmendmentEntrypoints(unittest.TestCase):
    def test_import_cli_supersedes_cannot_publish_partial_amendment(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            store = Store(root / 'manual.sqlite')
            original = extracted()
            store.put(original)
            revision = amend(original, partial=True)
            raw = financial_document().replace(b'>10-K<', b'>10-K/A<')
            doc = revision['document']
            doc['original_sha256'] = sha256(raw).hexdigest()
            filing = dict(FILING, accessionNumber=doc['accession'], form=doc['form'],
                          filingDate=doc['published_on'])
            (root / 'report.htm').write_bytes(raw)
            (root / 'snapshot.json').write_text(json.dumps(revision), encoding='utf-8')
            (root / 'index.json').write_text(json.dumps({'cik': CIK, 'filings': {'recent': arrays(filing)}}),
                                             encoding='utf-8')
            result = subprocess.run([
                sys.executable, '-m', 'hiwd_company', 'import-original', '--snapshot', str(root / 'snapshot.json'),
                '--html', str(root / 'report.htm'), '--index', str(root / 'index.json'), '--db', str(store.path),
                '--supersedes', ACC, original['document']['original_sha256'],
            ], capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('amendment_requires_review', result.stderr)
            self.assertEqual(store.read(CIK)['document']['accession'], ACC)
            self.assertIsNone(store.read(CIK, doc['accession'], doc['original_sha256']))

    def test_legacy_amendment_is_unreadable_by_both_api_keys_and_review_cli_rejects_it(self):
        with tempfile.TemporaryDirectory() as root:
            cache_path = Path(root) / 'research.sqlite'
            report_path = Path(str(cache_path) + '.reports.sqlite')
            old_store = Store(report_path)
            original = extracted()
            legacy = deepcopy(original)
            legacy['schema_version'] = 3
            old_store.put(legacy)
            revision = amend(original, partial=True)
            legacy_revision = {**revision, 'schema_version': 3}
            with old_store.connect() as db:
                old_store._put(db, legacy_revision, (ACC, original['document']['original_sha256']))
            research = Research(cache_path)
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler_for(Store(Path(root) / 'manual.sqlite'), research))
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            doc = revision['document']
            original_path = f'/api/reader?cik={CIK}&accession={ACC}'
            revision_path = f"/api/reader?cik={CIK}&accession={doc['accession']}"

            def get(route):
                connection = HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                try:
                    connection.request('GET', route)
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    connection.close()

            try:
                self.assertEqual(get(original_path), (409, {'status': 'needs_semantic_review'}))
                self.assertEqual(get(revision_path)[0], 404)
                self.assertEqual(get(revision_path + '&version=' + doc['original_sha256']),
                                 (409, {'status': 'needs_semantic_review'}))
                self.assertEqual(research.store.attest(original), 'attested')
                status, read = get(original_path)
                self.assertEqual(status, 200)
                for key in ('accession', 'published_on', 'report_end', 'original_sha256'):
                    self.assertEqual(read['document'][key], original['document'][key])
                research.store.stage_revision(revision)
                decision = research.store.revision_review(CIK, doc['accession'], doc['original_sha256'])
                decision['note'] = 'The partial candidate is a negative fixture.'
                path = Path(root) / 'decision.json'
                path.write_text(json.dumps(decision), encoding='utf-8')
                result = subprocess.run([
                    sys.executable, '-m', 'hiwd_company', 'review-revision', '--research-cache', str(cache_path),
                    '--cik', CIK, '--accession', doc['accession'], '--sha', doc['original_sha256'], '--decision', str(path),
                ], capture_output=True, text=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('partial_amendment_cannot_replace_baseline', result.stderr)
                self.assertEqual(research.store.read(CIK)['document']['accession'], ACC)
                self.assertEqual(get(revision_path)[0], 404)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                research.close()


class RetryCache(unittest.TestCase):
    def test_selected_fresh_failure_does_not_lock_out_explicit_retry(self):
        with tempfile.TemporaryDirectory() as root:
            clock = lambda: datetime.fromisoformat(STAMP)
            research = Research(Path(root) / 'research.sqlite', clock=clock)
            saved = {'status': 'complete', 'observed_at': STAMP, 'latest_accession': ACC,
                     'selected_accession': ACC, 'fetched_accessions': [ACC], 'directory_status': 'observed',
                     'report': {'requested_accession': ACC, 'checked_at': STAMP, 'status': 'retryable_failure'}}
            research.cache.save_report(CIK, saved)
            try:
                with patch.object(research, 'run', return_value={**saved, 'report': {
                    **saved['report'], 'status': 'verified'}}) as run:
                    self.assertEqual(research.submit(CIK)['status'], 'pending')
                    self.assertEqual(research.tasks[CIK].result(2)['report']['status'], 'verified')
                    run.assert_called_once_with(CIK, None)
                verified = research.status(CIK)
                research.cache.save_report(CIK, verified)
                with patch.object(research, 'run') as run:
                    self.assertEqual(research.submit(CIK)['report']['status'], 'verified')
                    run.assert_not_called()
            finally:
                research.close()

    def test_verified_report_reuses_stored_facts_without_fetching(self):
        with tempfile.TemporaryDirectory() as root:
            research = Research(Path(root) / 'cache.sqlite', clock=lambda: datetime.fromisoformat(STAMP))
            data = extracted()
            research.store.put(data)
            receipt = {'report': {'checked_at': STAMP}, 'receipts': {}, 'directory_status': 'observed'}
            record = {'original_url': data['document']['original_url'], 'accession': ACC,
                      'report_end': data['document']['report_end'], 'form': data['document']['form'],
                      'is_amendment': False}
            try:
                with patch.object(research.source, 'fetch', side_effect=SourceUnavailable('fetch_failed')) as fetch:
                    research.materialize(ISSUER, {}, record, receipt, research.store.reports(CIK))
                    fetch.assert_not_called()
                self.assertEqual(receipt['directory_status'], 'observed')
                self.assertEqual(receipt['report']['status'], 'verified')
                self.assertTrue(receipt['report']['reused'])
                self.assertEqual(len(research.store.read(CIK)['facts']), 2)
            finally:
                research.close()


class MetricSemantics(unittest.TestCase):
    def test_md_and_a_metric_without_primary_statement_structure_is_rejected(self):
        raw = financial_document().replace(b'Income tax expense', b'Recruiting costs').replace(b'Net income', b'Adjusted snapshot')
        result = extracted(raw)
        self.assertEqual({fact['metric'] for fact in result['facts']}, {'assets'})

    def test_tax_and_profit_scope_are_distinct(self):
        stmt = {'income_statement'}
        net = row_meaning('revenue', 'RevenueFromContractWithCustomerExcludingAssessedTax', 'Total revenue', stmt)
        gross = row_meaning('revenue', 'RevenueFromContractWithCustomerIncludingAssessedTax', 'Total revenue', stmt)
        self.assertNotEqual(net[0], gross[0])
        self.assertIsNone(row_meaning('net_income', 'NetIncomeLoss', 'Consolidated Net Income', stmt))
        self.assertEqual(row_meaning('net_income', 'ProfitLoss', 'Consolidated Net Income', stmt)[0], 'profit_consolidated')
        self.assertEqual(row_meaning('net_income', 'NetIncomeLoss', 'Net Income Attributable to Shareowners', stmt)[0],
                         'profit_parent')

    def test_bank_deposits_with_banks_and_after_provision_are_excluded(self):
        self.assertIsNone(row_meaning('deposits', 'Deposits', 'Deposits with banks', {'balance_sheet'}))
        self.assertEqual(row_meaning('deposits', 'Deposits', 'Deposits (included $100 at fair value)',
                                     {'balance_sheet'})[0], 'deposits')
        self.assertIsNone(row_meaning('net_interest', 'InterestIncomeExpenseNet',
                                      'Net interest income after provision', {'income_statement'}))


class MarketNavigation(unittest.TestCase):
    def test_four_samples_keep_issuer_ids_separate_from_cik_and_security(self):
        catalog = market_issuers()
        for code in ('00700.HK', '09988.HK', '600519.SH', '601398.SH'):
            result = search_market(code, catalog)[0]
            self.assertEqual(result['matched_tickers'], [code])
            self.assertNotIn('cik', result)
            self.assertEqual(result['status'], 'authorization_blocked')
        self.assertEqual(search_market('01398.HK', catalog)[0]['issuer_id'],
                         search_market('601398.SH', catalog)[0]['issuer_id'])

    def test_exchange_links_are_approved_home_pages_only(self):
        for url in ('https://www.hkexnews.hk/', 'https://www.hkexnews.hk/announcements', 'https://www.sse.com.cn/?stock=600519',
                    'http://www.cninfo.com.cn/', 'https://outside.invalid/'):
            with self.assertRaisesRegex(ValueError, 'unapproved_market_navigation'):
                navigation_url(url)
