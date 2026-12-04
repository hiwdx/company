"""Cross-report comparisons use only verified stored evidence, without network."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hiwd_company.domain import EvidenceError, yoy
from hiwd_company.history import cross_report_comparable, history_comparison
from hiwd_company.public_web import Reader
from hiwd_company.publication import build
from hiwd_company.store import Store

ROOT = Path(__file__).resolve().parents[1]
FILES = ['0000320193-24-000123', '0000320193-25-000079', '0000320193-26-000026']


def reports():
    return [json.loads((ROOT / 'data/reports' / (name + '.json')).read_text()) for name in FILES]


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.reports = reports()
        self.selected = self.reports[-1]

    def revenue(self, result):
        return next(s for s in result['series'] if s['metric'] == 'revenue')

    def test_three_verified_annual_reports_and_own_evidence(self):
        series = self.revenue(history_comparison(self.selected, self.reports, '1000000'))
        self.assertEqual([p['period_end'] for p in series['points']], ['2024-09-28', '2025-09-27', '2026-09-26'])
        self.assertEqual([p['value'] for p in series['points']], ['391,035.00', '416,161.00', '478,834.00'])
        for point in series['points']:
            self.assertEqual(point['fact']['version'], point['accession'])
            self.assertEqual(point['fact']['original_sha256'], point['report_sha256'])
            self.assertTrue(point['fact']['source_url'].endswith('.htm'))
        self.assertEqual(len(series['sparkline']), 3)

    def test_historical_share_never_reads_future(self):
        result = self.revenue(history_comparison(self.reports[1], self.reports, '1000000'))
        self.assertEqual([p['period_end'] for p in result['points']], ['2024-09-28', '2025-09-27'])

    def test_previous_comparative_conflict_excluded_and_no_interpolation(self):
        changed = copy.deepcopy(self.reports)
        previous = next(f for f in changed[2]['facts'] if f['metric'] == 'revenue' and f['slot'] == 'prior')
        previous['value'] = '416160000000'
        series = self.revenue(history_comparison(changed[2], changed, '1000000'))
        self.assertEqual([p['period_end'] for p in series['points']], ['2024-09-28', '2026-09-26'])
        self.assertEqual(series['excluded_conflict_periods'], 1)
        self.assertEqual(series['sparkline'], '')

    def test_mismatched_currency_scope_period_semantics_and_versions(self):
        anchor = next(f for f in self.selected['facts'] if f['metric'] == 'revenue' and f['slot'] == 'current')
        for key, value in [('currency', 'TWD'), ('accounting_standard', 'IFRS_IASB'),
                           ('scope', 'segment'), ('concept', 'DifferentConcept'),
                           ('period_kind', 'quarter'), ('semantic', 'other')]:
            other = copy.deepcopy(anchor)
            other[key] = value
            if key == 'currency':
                other['unit'] = value
            with self.subTest(key=key), self.assertRaises(EvidenceError):
                cross_report_comparable(anchor, other)
        # Existing same-report comparison remains strict on version.
        old = next(f for f in self.reports[1]['facts'] if f['metric'] == 'revenue' and f['slot'] == 'current')
        with self.assertRaisesRegex(EvidenceError, 'incomparable_version'):
            yoy(anchor, old)

    def test_duplicate_period_is_quarantined(self):
        changed = copy.deepcopy(self.reports)
        changed.append(copy.deepcopy(changed[1]))
        series = self.revenue(history_comparison(changed[2], changed, '1000000'))
        self.assertEqual([p['period_end'] for p in series['points']], ['2024-09-28', '2026-09-26'])
        self.assertEqual(series['excluded_conflict_periods'], 1)

    def test_unverified_wrong_issuer_and_amendment_excluded(self):
        changed = copy.deepcopy(self.reports)
        for report in changed[:2]:
            report['document']['is_amendment'] = True
        self.assertEqual(history_comparison(changed[2], changed, '1000000')['series'], [])

    def test_public_reader_uses_only_existing_approved_reports(self):
        with tempfile.TemporaryDirectory() as root:
            reader = Reader(build(), Store(Path(root) / 'published.sqlite'))
            with patch('socket.socket', side_effect=AssertionError('network forbidden')):
                status, result = reader.output('/api/reader', (('cik', '0000320193'),
                    ('accession', FILES[-1]), ('version', self.selected['document']['original_sha256']),
                    ('unit', 'millions')))
            self.assertEqual(status, 200)
            self.assertEqual(len(self.revenue(result['history_comparison'])['points']), 3)


if __name__ == '__main__':
    unittest.main()
