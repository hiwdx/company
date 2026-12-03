"""Offline, fail-closed decisions for a candidate automatic deployment.

No network access or credentials. Evidence is collected by a trusted controller;
this module alone is not a deployment authorization or a credential boundary.
"""
import re

SHA = re.compile(r'^[0-9a-f]{40}$')
SENSITIVE_PATH = re.compile(
    r'^(?:\.github/|deployment/|Dockerfile$|fly(?:\.|$)|requirements(?:[./-]|$)|'
    r'pyproject\.toml$|poetry\.lock$|package(?:-lock)?\.json$|'
    r'hiwd_company/(?:maintenance|sec|public_window|public_research_worker|'
    r'parser_confinement|public_release|publication)\.py$)')
# This cannot detect disguised changes. Human review and trusted workflow controls
# remain mandatory; it merely rejects recognizable policy-sensitive changes.
SENSITIVE_PATCH = re.compile(
    r'(?i)(?:HIWD_(?:SEC|PUBLIC_RESEARCH|PUBLIC_SEC|AUTO_RELEASE)|'
    r'max_(?:tasks|requests)|daily_(?:budget|limit)|request_budget|'
    r'authorization_id|sec_10k_10q|auto_?stop|auto_?start|'
    r'FLY_API_TOKEN|github\.token|secrets\.|permissions\s*:)')


def evaluate(e):
    reasons = []
    def need(condition, reason):
        if not condition:
            reasons.append(reason)

    baseline, target = e.get('baseline'), e.get('target')
    need(isinstance(baseline, str) and bool(SHA.fullmatch(baseline)), 'missing_baseline')
    need(isinstance(target, str) and bool(SHA.fullmatch(target)), 'invalid_target')
    need(baseline != target, 'already_deployed')
    need(e.get('switch') is True and e.get('cancelled') is False, 'stopped_or_cancelled')
    need(e.get('baseline_ancestor') is True and e.get('complete_history') is True, 'history_incomplete')
    need(e.get('main_sha') == target, 'stale_main')
    need(e.get('protected_rules_verified') is True and e.get('credential_isolated') is True,
         'unverified_security_boundary')
    machine = e.get('machine') or {}
    need(machine.get('identity_verified') is True and machine.get('cordoned') is False
         and machine.get('manually_stopped') is False, 'machine_not_safe')
    need(machine.get('research_enabled') in (True, False), 'unknown_research_state')
    if machine.get('research_enabled') is True:
        need(machine.get('research_mode') == 'continuous'
             and machine.get('authorization_id') == 'po-pr29-continuous-20261202'
             and machine.get('scope') == 'sec_10k_10q', 'research_authorization_mismatch')
    ci = e.get('latest_ci') or {}
    for name in ('probe-checks.yml', 'apple-reader.yml'):
        run = ci.get(name) or {}
        need(run.get('sha') == target and run.get('event') == 'push'
             and run.get('status') == 'completed' and run.get('conclusion') == 'success'
             and run.get('latest') is True and run.get('same_repository') is True,
             'ci_not_current:' + name)
    need(e.get('run_attempt') == 1, 'duplicate_or_rerun')

    commits = e.get('first_parent_commits')
    prs = e.get('merged_prs')
    if not isinstance(commits, list) or not commits or not isinstance(prs, list) or len(commits) != len(prs):
        reasons.append('missing_merge_evidence')
        return reasons
    for commit, pr in zip(commits, prs):
        need(isinstance(commit, str) and bool(SHA.fullmatch(commit)) and pr.get('merge_sha') == commit
             and pr.get('merged') is True and pr.get('base') == 'main'
             and pr.get('same_repository') is True and pr.get('head_from_fork') is False,
             'untrusted_merge')
        need(pr.get('review_head') == pr.get('head_sha') and pr.get('pm_review_recorded') is True
             and pr.get('review_later_withdrawn') is False, 'missing_current_pm_review')
        files = pr.get('files')
        if not isinstance(files, list) or not files or pr.get('files_complete') is not True:
            reasons.append('missing_file_evidence')
            continue
        for f in files:
            path, patch = f.get('path'), f.get('patch')
            if (not isinstance(path, str) or not path or path.startswith('/')
                    or '..' in path.split('/') or not isinstance(patch, str)):
                reasons.append('uninspectable_change')
            elif SENSITIVE_PATH.search(path) or SENSITIVE_PATCH.search(patch):
                reasons.append('sensitive_change_requires_po')
    return reasons
