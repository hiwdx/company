from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import unittest

from hiwd_company.publication import approved_revenue_facts, build
from hiwd_company.reader import read_model
from hiwd_company.store import validate_dataset

ROOT = Path(__file__).resolve().parents[1]


class RevenueCompositionTests(unittest.TestCase):
    def setUp(self):
        self.whitelist = json.loads((ROOT / 'deployment/revenue-whitelist.json').read_text())
        self.manifest = json.loads((ROOT / 'deployment/publication.json').read_text())
        self.data = json.loads((ROOT / 'data/reports/0000320193-26-000026.json').read_text())
        self.entry = next(row for row in self.manifest['reports'] if row['accession'] == self.data['document']['accession'])

    def test_public_catalogue_only_contains_nine_reviewed_components(self):
        catalogue = build()
        facts = [f for report in catalogue['reports'] for f in report['facts']
                 if f['metric'] == 'segment_revenue']
        self.assertEqual(len(facts), 9)
        self.assertTrue(all(not report['narrative'] for report in catalogue['reports']))
        for report in catalogue['reports']:
            if any(f['metric'] == 'segment_revenue' for f in report['facts']):
                self.assertTrue(read_model(report)['segment_groups'])

    def test_report_version_fact_and_dimension_are_all_required(self):
        self.assertEqual(len(approved_revenue_facts(self.data, self.entry, self.whitelist)), 2)
        for change in ('report', 'original', 'dimension', 'identity', 'verification'):
            with self.subTest(change=change):
                data, entry, whitelist = deepcopy(self.data), deepcopy(self.entry), deepcopy(self.whitelist)
                row = next(item for item in whitelist['reports'] if item['accession'] == entry['accession'])
                if change == 'report': row['report_sha256'] = '0' * 64
                elif change == 'original': row['original_sha256'] = '0' * 64
                elif change == 'dimension': row['facts'][0]['members'][0][1] = 'wrong'
                elif change == 'identity': row['facts'][0]['id'] = 'unknown'
                else: next(f for f in data['facts'] if f['id'] == row['facts'][0]['id'])['verification'] = 'unreviewed'
                self.assertEqual(approved_revenue_facts(data, entry, whitelist), [])

    def test_independent_dimensions_each_reconcile_without_cross_summing(self):
        original = [f for f in self.data['facts'] if f['metric'] == 'segment_revenue']
        for fact in deepcopy(original):
            fact['id'] += '-region'
            fact['members'][0][0] = 'srt:GeographicalAreasAxis'
            self.data['facts'].append(fact)
        validate_dataset(self.data)
        groups = read_model(self.data)['segment_groups']
        self.assertEqual({g['dimension'] for g in groups}, {'产品与服务', '地区'})
        self.assertEqual([len(g['items']) for g in groups], [2, 2])
        self.assertTrue(all(sum(Decimal(x['share']) for x in g['items']) == 100 for g in groups))

    def test_mismatch_hides_only_affected_dimension_and_keeps_financials(self):
        originals = [f for f in self.data['facts'] if f['metric'] == 'segment_revenue']
        for fact in deepcopy(originals):
            fact['id'] += '-region'
            fact['members'][0][0] = 'srt:GeographicalAreasAxis'
            self.data['facts'].append(fact)
        originals[0]['value'] = '1'
        model = read_model(self.data)
        self.assertTrue(model['rows'])
        self.assertEqual([g['dimension'] for g in model['segment_groups']], ['地区'])

    def test_ambiguous_axes_and_nonmatching_period_do_not_display(self):
        for problem in ('axes', 'period', 'currency', 'missing_members'):
            data = deepcopy(self.data)
            facts = [f for f in data['facts'] if f['metric'] == 'segment_revenue']
            if problem == 'axes':
                for n, fact in enumerate(facts):
                    fact['members'].append(['x:RegionAxis', 'x:Region' + str(n)])
            elif problem == 'period': facts[0]['period_start'] = '2025-10-01'
            elif problem == 'currency': facts[0]['currency'] = 'TWD'
            else: facts[0]['members'] = []
            self.assertEqual(read_model(data)['segment_groups'], [], problem)
            self.assertTrue(read_model(data)['rows'])

    def test_nvidia_displays_business_axis_and_keeps_all_evidence(self):
        data = json.loads((ROOT / 'data/reports/0001045810-26-000021.json').read_text())
        group = read_model(data)['segment_groups'][0]
        self.assertEqual(group['dimension'], '业务分部')
        self.assertEqual(len(group['items']), 2)
        for item in group['items']:
            self.assertEqual(len(item['fact']['members']), 2)
            self.assertTrue(any('ConsolidationItemsAxis' in pair[0] for pair in item['fact']['members']))

    def test_prior_comparison_is_not_invented(self):
        items = read_model(self.data)['segment_groups'][0]['items']
        self.assertTrue(all('yoy' not in item for item in items))
        self.assertTrue(all(item['fact']['source_url'] and item['fact']['anchor'] for item in items))


if __name__ == '__main__':
    unittest.main()
