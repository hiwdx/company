"""Build the finite public catalogue from individually reviewed Git assets."""
import argparse
from copy import deepcopy
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
from pathlib import PurePosixPath
import re

from .catalog import ROOT, issuers
from .domain import ACCESSION
from .market_navigation import market_issuers
from .store import validate_dataset

SEC_RIGHTS = 'sec_edgar_public_facts_and_official_links'
SSE_HOME = 'https://www.sse.com.cn/'
SSE_RIGHTS = 'sse_text_link_homepage'


def approved_revenue_facts(data, entry, whitelist):
    """Allow only reviewed facts bound to this exact report and dimension."""
    if entry.get('publication_basis', 'reviewed_snapshot') != 'reviewed_snapshot':
        return []
    matches = [row for row in whitelist.get('reports', [])
               if row.get('accession') == data['document']['accession']]
    if len(matches) != 1:
        return []
    approved = matches[0]
    if (whitelist.get('schema') != 1 or approved.get('report_sha256') != entry.get('sha256')
            or approved.get('original_sha256') != data['document']['original_sha256']):
        return []
    allowed = approved.get('facts')
    if not isinstance(allowed, list) or not allowed:
        return []
    by_id = {fact['id']: fact for fact in data['facts']}
    if len({row.get('id') for row in allowed if isinstance(row, dict)}) != len(allowed):
        return []
    result = []
    for row in allowed:
        if not isinstance(row, dict):
            return []
        fact = by_id.get(row.get('id'))
        if (not fact or fact.get('metric') != 'segment_revenue'
                or fact.get('status') != 'verified'
                or fact.get('verification') != 'ixbrl_and_reviewed_statement_checkpoint'
                or fact.get('members') != row.get('members')
                or not fact.get('members')):
            return []
        result.append(fact)
    return result


def build(root=ROOT):
    manifest = json.loads((root / 'deployment/publication.json').read_bytes())
    if manifest['schema'] != 1:
        raise ValueError('unsupported publication manifest')
    whitelist = json.loads((root / 'deployment/revenue-whitelist.json').read_bytes())
    reports = []
    seen = set()
    for entry in manifest['reports']:
        key = entry['accession']
        if not ACCESSION.fullmatch(key) or key in seen or entry['rights'] != SEC_RIGHTS:
            raise ValueError('unapproved_public_report')
        date.fromisoformat(entry['reviewed_on'])
        raw = (root / 'data/reports' / (key + '.json')).read_bytes()
        if sha256(raw).hexdigest() != entry['sha256']:
            raise ValueError('publication_hash_mismatch')
        data = validate_dataset(json.loads(raw))
        basis = entry.get('publication_basis', 'reviewed_snapshot')
        if data['document']['accession'] != key:
            raise ValueError('publication_accession_mismatch')
        if basis == 'reviewed_snapshot':
            approved = (data.get('schema_version') == 2
                        and data['dataset_kind'] == 'real_official_reviewed_snapshot')
        elif basis == 'po_approved_sec_pilot':
            approval_ref = entry.get('publication_approval', {})
            if not isinstance(approval_ref, dict):
                approval_ref = {}
            approval_name = approval_ref.get('path', '')
            approval_rel = PurePosixPath(approval_name) if isinstance(approval_name, str) else PurePosixPath('')
            approval_path = (root / Path(*approval_rel.parts)).resolve()
            approval_path_valid = (bool(approval_rel.parts) and not approval_rel.is_absolute()
                                   and '..' not in approval_rel.parts
                                   and approval_path.is_relative_to(root.resolve()))
            try:
                if not approval_path_valid:
                    raise OSError('invalid_approval_record_path')
                approval_raw = approval_path.read_bytes()
                approval = json.loads(approval_raw)
            except (OSError, ValueError, TypeError):
                approval_raw, approval = b'', {}
            if not isinstance(approval, dict):
                approval = {}
            report_approval = approval.get('report', {})
            pilot_approval = approval.get('pilot', {})
            if not isinstance(report_approval, dict):
                report_approval = {}
            if not isinstance(pilot_approval, dict):
                pilot_approval = {}
            approval_valid = (
                approval_path_valid
                and sha256(approval_raw).hexdigest() == approval_ref.get('sha256')
                and approval.get('schema') == 1
                and approval.get('decision') == 'po_approved_publication'
                and approval.get('authority') == 'Product Owner explicit publication approval in the project conversation'
                and approval.get('instruction') == (
                    '我作为 PO，批准公开发布 Issue #23 已核验的 Adobe 10-Q（accession：0000796343-26-000156），'
                    '以 PR #25 审核绑定的报告文件及原文 SHA-256 为准。')
                and approval.get('pm_review') == 'https://github.com/hiwdx/company/pull/25#pullrequestreview-6130528246'
                and approval.get('approved_on') == entry['reviewed_on']
                and report_approval.get('accession') == key
                and report_approval.get('file_sha256') == sha256(raw).hexdigest() == entry['sha256']
                and report_approval.get('original_sha256') == data['document'].get('original_sha256')
                and isinstance(entry.get('pilot_run_id'), str)
                and re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', entry['pilot_run_id']) is not None
                and pilot_approval.get('run_id') == entry['pilot_run_id']
                and re.fullmatch(r'https://github\.com/hiwdx/company/issues/23#issuecomment-\d+',
                                 pilot_approval.get('acceptance_record', '')) is not None
                and re.fullmatch(r'https://github\.com/hiwdx/company/issues/23#issuecomment-\d+',
                                 pilot_approval.get('pm_acceptance_record', '')) is not None
                and bool(pilot_approval.get('pm_acceptance_scope')))
            approved = (approval_valid
                        and data.get('schema_version') == 4
                        and data['dataset_kind'] == 'real_official_auto_verified'
                        and data.get('acquisition_mode') == 'sec_on_demand'
                        and data['document'].get('verification_status') == 'financials_verified'
                        and data['document'].get('form') in ('10-K', '10-Q')
                        and not data['document'].get('is_amendment')
                        and bool(data.get('facts')))
        else:
            approved = False
        if not approved:
            raise ValueError('publication_basis_not_approved_for_evidence')
        # All narrative remains private. A pinned report, original hash,
        # fact ID and exact dimension must all match the approved allowlist.
        approved_segments = approved_revenue_facts(data, entry, whitelist)
        data['narrative'] = []
        data['facts'] = [fact for fact in data['facts'] if fact['metric'] != 'segment_revenue'] + approved_segments
        validate_dataset(data)
        reports.append(data)
        seen.add(key)
    markets = {row['issuer_id']: row for row in market_issuers()}
    navigation = []
    for entry in manifest['navigation']:
        date.fromisoformat(entry['reviewed_on'])
        if entry['url'] != SSE_HOME or entry['rights'] != SSE_RIGHTS or entry['issuer_id'] not in markets:
            raise ValueError('unapproved_public_link')
        row = deepcopy(markets.pop(entry['issuer_id']))
        row['sources'] = [source for source in row['sources'] if source['url'] == SSE_HOME]
        if not row['sources']:
            raise ValueError('unknown_exchange_link')
        navigation.append(row)
    public_issuers = {}
    reviewed_catalogue = {row['cik']: row for row in issuers()}
    for report in reports:
        issuer = report['issuer']
        cik = issuer['cik']
        if cik in reviewed_catalogue:
            public_issuers[cik] = reviewed_catalogue[cik]
            continue
        # New pilot issuers come only from a hash-pinned, approved report.
        # SEC-derived issuer identity and ticker are the search labels; no
        # company-specific code or expected financial values are added here.
        if not issuer.get('securities'):
            raise ValueError('public_issuer_missing_security_identity')
        public_issuers[cik] = {**issuer, 'aliases': issuer.get('aliases', [])}
    return {'reports': reports, 'issuers': list(public_issuers.values()), 'navigation': navigation}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args()
    catalogue = build()
    if not any(row['facts'] for row in catalogue['reports']):
        raise SystemExit('no reviewed public financial data')
    options.output.write_text(json.dumps(catalogue, separators=(',', ':'), ensure_ascii=False), encoding='utf-8')


if __name__ == '__main__':
    main()
