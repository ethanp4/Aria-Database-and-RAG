"""AI assist panel (Figma Data Screen 2093:80-2093:104): a RULE-BASED suggestion built
from the refund's risk factors, its reason and the customer's refund history.

It is not a model decision and never acts: it only reads, and staff still click Approve
or Decline (each behind its own confirmation). When the signals point both ways it says
it is unsure instead of guessing. Staff/admin only (it explains risk factors).
Staff can turn it off; the choice is kept in the session (SESSION_KEY).
"""
from .models import Refund

SESSION_KEY = 'refund_assist_off'

# reasons where the problem was on our side: they argue for the customer
MERCHANT_FAULT = (Refund.Reason.DAMAGED, Refund.Reason.NOT_AS_DESCRIBED, Refund.Reason.LATE_DELIVERY)
DUPLICATE = 'duplicate_attempts'


def is_on(request):
    return not request.session.get(SESSION_KEY, False)


def suggest(refund, declined_before=0):
    """Suggestion for one requested refund, or None once it has been decided.

    Returns {kind: 'approve'|'review'|'unsure', title, confidence, against, in_favour}.
    declined_before: the customer's earlier declined refunds (counts against).
    """
    if refund.status != Refund.Status.REQUESTED:
        return None
    factors = refund.risk_factors if isinstance(refund.risk_factors, list) else []
    codes = {f.get('code') for f in factors if isinstance(f, dict)}
    against = [f['label'] for f in factors if isinstance(f, dict) and f.get('label')]
    if declined_before:
        noun = 'refund was' if declined_before == 1 else 'refunds were'
        against.append(f'{declined_before} earlier {noun} declined')
    in_favour = []
    if refund.reason in MERCHANT_FAULT:
        in_favour.append(f'Reason points to a problem on our side ({refund.get_reason_display().lower()})')
    if not against:
        in_favour.append('No risk signals on this order or account')

    level = refund.risk_level
    if level == Refund.RiskLevel.LOW and DUPLICATE not in codes and not declined_before:
        return {'kind': 'approve', 'confidence': 'High confidence' if not against else 'Medium confidence',
                'title': 'Looks routine. Approve if the items and amount check out.',
                'against': against, 'in_favour': in_favour}
    if level == Refund.RiskLevel.HIGH and refund.reason not in MERCHANT_FAULT:
        return {'kind': 'review', 'confidence': 'High confidence',
                'title': 'Check the order history before you decide.',
                'against': against, 'in_favour': in_favour}
    return {'kind': 'unsure', 'confidence': 'Low confidence',
            'title': 'The signals conflict, so this suggestion may be wrong. Decide on the evidence.',
            'against': against, 'in_favour': in_favour}


def suggest_for_queue(refunds):
    """One queue-level suggestion over the requested refunds on screen, or None.

    Priority: duplicate attempts on high-risk requests (offer to select them for review),
    then duplicate attempts that are not high risk (unsure: no rows selected), then two or
    more routine low-risk requests (offer to select them). Never selects or decides on its own:
    "Select" only ticks checkboxes; approving still needs the bulk confirmation.
    """
    open_rows = [r for r in refunds if r.status == Refund.Status.REQUESTED]

    def has_dup(r):
        return any(isinstance(f, dict) and f.get('code') == DUPLICATE for f in (r.risk_factors or []))

    dup_high = [r for r in open_rows if has_dup(r) and r.risk_level == Refund.RiskLevel.HIGH]
    if dup_high:
        n = len(dup_high)
        return {'kind': 'review', 'confidence': 'High confidence', 'ids': [r.pk for r in dup_high],
                'title': f'Review {n} high-risk {"refund" if n == 1 else "refunds"} with earlier duplicate attempts.',
                'detail': 'The customer already tried to refund these items. Open each one before deciding.'}
    dup_other = [r for r in open_rows if has_dup(r)]
    if dup_other:
        n = len(dup_other)
        return {'kind': 'unsure', 'confidence': 'Low confidence', 'ids': [],
                'title': f'Possible duplicates: {n} {"refund" if n == 1 else "refunds"}.',
                'detail': 'These may be legitimate partial refunds. Review each one.'}
    routine = [r for r in open_rows if suggest(r)['kind'] == 'approve' and not r.risk_factors]
    if len(routine) >= 2:
        n = len(routine)
        return {'kind': 'approve', 'confidence': 'High confidence', 'ids': [r.pk for r in routine],
                'title': f'{n} low-risk refunds look routine.',
                'detail': 'No risk signals on these orders or accounts. Check the items, then approve them together.'}
    return None
