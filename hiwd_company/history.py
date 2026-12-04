"""Conservative cross-report history from already public, verified reports."""
from datetime import date
from decimal import Decimal
from .domain import EvidenceError, display_amount, number, verify_fact
from .store import validate_dataset

SAME = ('metric', 'concept', 'currency', 'unit', 'scale', 'period_kind',
        'accounting_standard', 'scope', 'cik', 'semantic')
BARS = '▁▂▃▄▅▆▇█'


def cross_report_comparable(anchor, candidate):
    """Distinct from same-report yoy; both facts retain their own versions."""
    verify_fact(anchor)
    verify_fact(candidate)
    for key in SAME:
        if anchor.get(key) != candidate.get(key):
            raise EvidenceError('history_incomparable_' + key)
    if anchor['scope'] != 'consolidated':
        raise EvidenceError('history_nonconsolidated')
    if anchor['period_kind'] != 'instant':
        days = lambda f: (date.fromisoformat(f['period_end']) - date.fromisoformat(f['period_start'])).days + 1
        if abs(days(anchor) - days(candidate)) > 7:
            raise EvidenceError('history_period_length_mismatch')


def _current(data, metric):
    doc = data['document']
    return next((f for f in data['facts'] if f['metric'] == metric
                 and f.get('slot', 'current' if f['period_end'] == doc['report_end'] else 'prior') == 'current'), None)


def history_comparison(selected, reports, divisor):
    """Return only compatible public reports at or before the selected report."""
    validate_dataset(selected)
    doc, cik = selected['document'], selected['issuer']['cik']
    if (doc['form'] not in ('10-K', '10-Q') or doc.get('is_amendment')
            or doc.get('verification_status', 'financials_verified') != 'financials_verified'):
        return {'series': []}
    # Bound per-request work and never look forward beyond the selected version.
    candidates = []
    for data in reports:
        try:
            validate_dataset(data)
            d = data['document']
            if (data['issuer']['cik'] == cik and d['form'] == doc['form'] and not d.get('is_amendment')
                    and d.get('verification_status', 'financials_verified') == 'financials_verified'
                    and d['report_end'] <= doc['report_end'] and d['published_on'] <= doc['published_on']):
                candidates.append(data)
        except (EvidenceError, ValueError, TypeError, KeyError):
            continue
    candidates.sort(key=lambda d: (d['document']['report_end'], d['document']['published_on']), reverse=True)
    candidates = candidates[:16]
    result = []
    for metric, label in (('revenue', '收入'), ('net_income', '净利润'),
                          ('operating_income', '营业利润'), ('operating_cash_flow', '经营现金流'),
                          ('assets', '总资产'), ('liabilities', '总负债')):
        anchor = _current(selected, metric)
        if not anchor:
            continue
        groups = {}
        observations = {}
        for report in candidates:
            d = report['document']
            current = _current(report, metric)
            if current:
                try:
                    cross_report_comparable(anchor, current)
                    groups.setdefault(current['period_end'], []).append((current, d))
                except EvidenceError:
                    pass
            # A later report's verified comparative fact can expose a restatement.
            for fact in report['facts']:
                if fact.get('metric') != metric or fact.get('slot') != 'prior':
                    continue
                try:
                    cross_report_comparable(anchor, fact)
                    observations.setdefault(fact['period_end'], set()).add(number(fact['value']))
                except EvidenceError:
                    pass
        points, conflicts = [], 0
        for end, group in groups.items():
            # Multiple current versions are ambiguous even if their values agree.
            if len(group) != 1:
                conflicts += 1
                continue
            fact, source_doc = group[0]
            if any(v != number(fact['value']) for v in observations.get(end, set())):
                conflicts += 1
                continue
            points.append({'period_start': fact.get('period_start'), 'period_end': end,
                           'value': display_amount(fact, divisor), 'fact': fact,
                           'accession': source_doc['accession'],
                           'report_sha256': source_doc['original_sha256']})
        points.sort(key=lambda item: item['period_end'])
        if len(points) < 2:
            continue
        values = [number(item['fact']['value']) for item in points]
        low, high = min(values), max(values)
        days_between = [(date.fromisoformat(b['period_end']) - date.fromisoformat(a['period_end'])).days
                        for a, b in zip(points, points[1:])]
        annual_step = doc['form'] == '10-K' or anchor['period_kind'] == 'year_to_date'
        contiguous = all((350 <= days <= 371) if annual_step else (70 <= days <= 110)
                         for days in days_between)
        # Never imply a continuous series through an omitted/conflicting period.
        spark = (''.join(BARS[3 if low == high else min(7, int((v - low) * Decimal(7) / (high - low)))]
                         for v in values) if contiguous and not conflicts else '')
        if metric == 'net_income' and anchor.get('concept') == 'ProfitLoss':
            label = '合并净利润'
        label = anchor.get('semantic_label') or label
        result.append({'metric': metric, 'label': label, 'period_kind': anchor['period_kind'],
                       'unit': anchor['currency'], 'points': points, 'sparkline': spark,
                       'excluded_conflict_periods': conflicts})
    return {'series': result}
