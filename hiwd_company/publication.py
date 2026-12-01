"""Build the finite public catalogue from individually reviewed Git assets."""
import argparse
from copy import deepcopy
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re

from .catalog import ROOT, issuers
from .domain import ACCESSION
from .market_navigation import market_issuers
from .store import validate_dataset

SEC_RIGHTS = 'sec_edgar_public_facts_and_official_links'
SSE_HOME = 'https://www.sse.com.cn/'
SSE_RIGHTS = 'sse_text_link_homepage'


def build(root=ROOT):
    manifest = json.loads((root / 'deployment/publication.json').read_bytes())
    if manifest['schema'] != 1:
        raise ValueError('unsupported publication manifest')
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
        elif basis == 'po_accepted_sec_pilot':
            approved = (isinstance(entry.get('pilot_run_id'), str)
                        and re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', entry['pilot_run_id']) is not None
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
        # Country-agnostic public view publishes verified numerical facts and
        # original links. Local annotations, narrative and segments stay local.
        data['narrative'] = []
        data['facts'] = [fact for fact in data['facts'] if fact['metric'] != 'segment_revenue']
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
