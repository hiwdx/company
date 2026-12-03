"""Group independently reviewed revenue dimensions without mixing categories."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP, localcontext

from .domain import EvidenceError, display_amount, number, verify_fact

AXIS_LABELS = {
    'ProductOrServiceAxis': '产品与服务',
    'ProductsAndServicesAxis': '产品与服务',
    'StatementBusinessSegmentsAxis': '业务分部',
    'OperatingSegmentsAxis': '业务分部',
    'GeographicalAreasAxis': '地区',
}


def members_of(fact):
    members = fact.get('members')
    if not isinstance(members, list) or not members:
        return None
    if any(not isinstance(pair, list) or len(pair) != 2 or
           not all(isinstance(value, str) and value for value in pair) for pair in members):
        return None
    pairs = tuple(sorted(map(tuple, members)))
    if len({axis for axis, _ in pairs}) != len(pairs):
        return None
    return pairs


def groups(components, revenue, divisor):
    if not revenue:
        return []
    try:
        verify_fact(revenue)
    except (EvidenceError, ValueError, KeyError, TypeError):
        return []
    if revenue.get('scope') != 'consolidated' or number(revenue['value']) <= 0:
        return []
    grouped = defaultdict(list)
    for fact in components:
        members = members_of(fact)
        if members and fact.get('slot', 'current') == 'current':
            grouped[tuple(axis for axis, _ in members)].append((members, fact))

    result = []
    keys = ('period_start', 'period_end', 'period_kind', 'currency', 'unit',
            'accounting_standard', 'version', 'source_url', 'cik', 'original_sha256')
    for axes, entries in sorted(grouped.items()):
        # Multiple changing axes can describe overlapping, non-additive facts.
        varying = sum(len({dict(members)[axis] for members, _ in entries}) > 1 for axis in axes)
        if varying > 1 or len({members for members, _ in entries}) != len(entries):
            continue
        try:
            for _, fact in entries:
                verify_fact(fact)
                if (fact.get('scope') != 'segment' or not isinstance(fact.get('segment'), str)
                        or not fact['segment'] or number(fact['value']) < 0
                        or any(fact.get(key) != revenue.get(key) for key in keys)):
                    raise EvidenceError('incomparable_segment')
            if sum((number(fact['value']) for _, fact in entries), Decimal(0)) != number(revenue['value']):
                continue
            items = []
            for _, fact in entries:
                with localcontext() as ctx:
                    ctx.prec = 34
                    share = (number(fact['value']) * 100 / number(revenue['value'])).quantize(
                        Decimal('.01'), rounding=ROUND_HALF_UP)
                items.append({'name': fact['segment'], 'amount': display_amount(fact, divisor),
                              'share': str(share), 'fact': fact})
        except (EvidenceError, ValueError, KeyError, TypeError):
            continue
        # Fixed auxiliary axes remain attached to each fact as evidence but
        # are not labels for the dimension being compared.
        varying_axes = [axis for axis in axes if len({dict(members)[axis] for members, _ in entries}) > 1]
        display_axes = varying_axes or [axis for axis in axes if axis.split(':')[-1] in AXIS_LABELS]
        labels = [AXIS_LABELS.get(axis.split(':')[-1], '披露分类') for axis in display_axes]
        result.append({'dimension': ' / '.join(dict.fromkeys(labels)) or '披露分类',
                       'items': items, 'total': revenue})
    return result
