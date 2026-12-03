"""Offline classification of individually reviewed 6-K financial attachments."""
from hashlib import sha256
import json

from .domain import EvidenceError
from .store import validate_dataset


def reviewed_6k(snapshot_bytes, receipt):
    """Return document-only evidence when an exact reviewed receipt matches.

    The receipt must come from a trusted, reviewed repository manifest, never
    user input. This does not parse numerical facts and is not wired to public research.
    Unknown, unreviewed and nonfinancial 6-K filings must not count as interim.
    """
    rejected = {'status': 'unverified', 'counts_as_interim': False}
    try:
        if (not isinstance(receipt, dict) or receipt.get('schema') != 1
                or receipt.get('classification') != 'reviewed_financial_statements'
                or receipt.get('snapshot_sha256') != sha256(snapshot_bytes).hexdigest()
                or not receipt.get('review_record')):
            return rejected
        data = validate_dataset(json.loads(snapshot_bytes))
        doc, issuer = data['document'], data['issuer']
        if (data.get('dataset_kind') != 'real_official_reviewed_snapshot'
                or doc['form'] != '6-K' or doc['verification_status'] != 'document_verified'
                or issuer['cik'] != receipt.get('cik') or doc['accession'] != receipt.get('accession')
                or doc['original_sha256'] != receipt.get('original_sha256')
                or doc['report_end'] != receipt.get('report_end')
                or doc['currency'] != receipt.get('currency')
                or doc['accounting_standard'] != receipt.get('accounting_standard')):
            return rejected
        expected = receipt.get('attachment')
        if not isinstance(expected, dict):
            return rejected
        attachments = [item for item in doc.get('attachments', [])
                       if item.get('url') == expected.get('url')
                       and item.get('sha256') == expected.get('sha256')
                       and item.get('status') == 'document_verified']
        if len(attachments) != 1 or receipt.get('periods') != ['quarter', 'year_to_date']:
            return rejected
        return {'status': 'reviewed_financial_attachment', 'counts_as_interim': True,
                'verification_status': 'document_verified', 'numeric_facts_verified': False,
                'cik': issuer['cik'], 'accession': doc['accession'], 'report_end': doc['report_end'],
                'currency': doc['currency'], 'accounting_standard': doc['accounting_standard'],
                'original_url': doc['original_url'], 'original_sha256': doc['original_sha256'],
                'attachment': attachments[0], 'periods': list(receipt['periods'])}
    except (ValueError, TypeError, KeyError, EvidenceError):
        return rejected


def reviewed_interim_coverage(reviewed_snapshots):
    """Count trusted reviewed financial 6-K snapshots once per issuer and period.

    This operates offline on (snapshot bytes, trusted manifest) pairs. It does
    not infer classification from a filing's form or its submission title and
    does not count a reviewed attachment as verified financial numbers.
    """
    periods = {}
    for snapshot, receipt in reviewed_snapshots:
        result = reviewed_6k(snapshot, receipt)
        if not result.get('counts_as_interim'):
            continue
        key = (result['cik'], result['report_end'])
        periods.setdefault(key, set()).add(result['accession'])
    return {
        'document_verified_periods': len(periods),
        'financials_verified_periods': 0,
        'periods': [{'cik': cik, 'report_end': end, 'accessions': sorted(periods[(cik, end)]),
                     'status': 'document_verified'} for cik, end in sorted(periods)],
    }
