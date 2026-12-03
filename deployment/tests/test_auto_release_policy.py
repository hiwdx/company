"""Offline negative cases: inputs are mocked and never contact GitHub or Fly."""
import copy
import unittest

from deployment.auto_release_policy import evaluate

B, T, H = 'a' * 40, 'b' * 40, 'c' * 40


def evidence():
    ci = {'sha': T, 'event': 'push', 'status': 'completed', 'conclusion': 'success',
          'latest': True, 'same_repository': True}
    return {'baseline': B, 'target': T, 'main_sha': T, 'switch': True, 'cancelled': False,
            'baseline_ancestor': True, 'complete_history': True, 'protected_rules_verified': True,
            'credential_isolated': True, 'run_attempt': 1,
            'machine': {'identity_verified': True, 'cordoned': False, 'manually_stopped': False,
                        'research_enabled': True, 'research_mode': 'continuous',
                        'authorization_id': 'po-pr29-continuous-20261202', 'scope': 'sec_10k_10q'},
            'latest_ci': {'probe-checks.yml': dict(ci), 'apple-reader.yml': dict(ci)},
            'first_parent_commits': [T],
            'merged_prs': [{'merge_sha': T, 'merged': True, 'base': 'main',
                            'same_repository': True, 'head_from_fork': False,
                            'head_sha': H, 'review_head': H, 'pm_review_recorded': True,
                            'review_later_withdrawn': False, 'files_complete': True,
                            'files': [{'path': 'hiwd_company/reader.py', 'patch': '+display = safe_value'}]}]}


class AutomaticReleaseDecisionTests(unittest.TestCase):
    def test_regular_backend_and_data_can_pass_the_decision(self):
        item = evidence()
        item['merged_prs'][0]['files'].append({'path': 'data/report.json', 'patch': '+verified fact'})
        self.assertEqual(evaluate(item), [])

    def test_cumulative_sensitive_change_cannot_hide_behind_later_safe_pr(self):
        item = evidence()
        first = copy.deepcopy(item['merged_prs'][0])
        first['merge_sha'] = 'd' * 40
        first['files'] = [{'path': 'deployment/policy.py', 'patch': '+changed'}]
        item['first_parent_commits'].insert(0, 'd' * 40)
        item['merged_prs'].insert(0, first)
        self.assertIn('sensitive_change_requires_po', evaluate(item))

    def test_direct_push_fork_old_review_and_incomplete_diff(self):
        for change, reason in [
            ({'merged': False}, 'untrusted_merge'), ({'head_from_fork': True}, 'untrusted_merge'),
            ({'review_head': B}, 'missing_current_pm_review'), ({'files_complete': False}, 'missing_file_evidence'),
            ({'review_later_withdrawn': True}, 'missing_current_pm_review')]:
            item = evidence()
            item['merged_prs'][0].update(change)
            self.assertIn(reason, evaluate(item))
        item = evidence()
        item['merged_prs'] = []
        self.assertIn('missing_merge_evidence', evaluate(item))

    def test_old_ci_switch_cancellation_and_rerun_fail_closed(self):
        item = evidence()
        item['latest_ci']['probe-checks.yml']['latest'] = False
        item['switch'], item['cancelled'], item['run_attempt'] = False, True, 2
        self.assertIn('ci_not_current:probe-checks.yml', evaluate(item))
        self.assertIn('stopped_or_cancelled', evaluate(item))
        self.assertIn('duplicate_or_rerun', evaluate(item))

    def test_baseline_ancestry_concurrent_main_and_boundaries(self):
        item = evidence()
        item.update(baseline=None, baseline_ancestor=False, main_sha=B, credential_isolated=False)
        errors = evaluate(item)
        for expected in ('missing_baseline', 'history_incomplete', 'stale_main', 'unverified_security_boundary'):
            self.assertIn(expected, errors)

    def test_stopped_cordoned_and_scope_mismatch_never_enable_research(self):
        item = evidence()
        item['machine'].update(cordoned=True, manually_stopped=True, scope='sec_all')
        self.assertIn('machine_not_safe', evaluate(item))
        self.assertIn('research_authorization_mismatch', evaluate(item))
        item['machine']['research_enabled'] = False
        self.assertNotIn('research_authorization_mismatch', evaluate(item))

    def test_security_patch_and_uninspectable_files_are_rejected(self):
        item = evidence()
        item['merged_prs'][0]['files'] = [{'path': 'hiwd_company/reader.py', 'patch': '+request_budget = 100'}]
        self.assertIn('sensitive_change_requires_po', evaluate(item))
        item['merged_prs'][0]['files'][0]['patch'] = None
        self.assertIn('uninspectable_change', evaluate(item))


if __name__ == '__main__':
    unittest.main()
