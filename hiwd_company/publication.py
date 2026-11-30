"""Build the finite public catalogue from individually reviewed Git assets."""
import argparse
from copy import deepcopy
from datetime import date
from hashlib import sha256
import json
from pathlib import Path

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
        if (data['document']['accession'] != key or data.get('schema_version') != 2
                or data['dataset_kind'] != 'real_official_reviewed_snapshot'):
            raise ValueError('publication_not_reviewed')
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
    public_issuers = {report['issuer']['cik'] for report in reports}
    return {'reports': reports, 'issuers': [row for row in issuers() if row['cik'] in public_issuers],
            'navigation': navigation}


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
