"""Order records as an Ask Aria source: a read-only, access-scoped order summary for the prompt.

Scoping (CLAUDE.md: order records access-scoped to the asking user's role/identity):
- Customers: only their own orders (filtered by account), and only when the question is about
  their order(s). An AR reference that isn't theirs reads exactly like one that doesn't exist.
- Staff and admin: the orders whose AR references they name; nothing without a reference.
- Guests: nothing (the chat endpoint requires sign-in anyway).

Fields: AR reference, status, dates, item names and quantities, totals, refund status. Never
card or payment data, risk scores, product cost, addresses or contact details. The text goes
into the prompt inside <order_records> tags as data, never instructions (views.py says so).
Reads only; nothing here can change an order or a refund (invariant 5).

Invariant 6: records alone (no policy chunk passed the threshold) may answer only a narrow
order-status question (is_status_question) with no off-topic words left over
(off_topic_words); anything else is refused by the view without calling the model.
"""
import re
from dataclasses import dataclass

from django.utils import timezone

from accounts.models import ROLE_ADMIN, ROLE_CUSTOMER, ROLE_STAFF
from orders.models import Order
from refunds.customer import status_label

from .query import STOP_WORDS

MAX_RECENT_ORDERS = 5
MAX_REFERENCES = 3

_REFERENCE = re.compile(r'\bar[\s-]?0*(\d{1,12})\b', re.IGNORECASE)
_ORDER_TALK = re.compile(
    r"\b(?:my|mine|our)\b(?:\s+\w+){0,3}?\s+"
    r"(?:orders?|package|packages|parcels?|deliver(?:y|ies)|shipments?|refunds?|purchases?|tracking)\b"
    r"|\b(?:i|we)\s+(?:ordered|bought|purchased)\b"
    r"|\bdid\s+(?:i|we)\s+(?:order|buy|purchase)\b",
    re.IGNORECASE,
)
# narrow order-status phrasings that order records alone may answer
_STATUS = re.compile(
    r"\bwhere(?:'?s|\s+is|\s+are)\s+(?:my|our)\b"
    r"|\bstatus\b"
    r"|\btrack(?:ing)?\b"
    r"|\bwhen\s+will\s+(?:my|our|it|they)\b.*\b(?:arrive|ship|come|get\s+here|be\s+delivered|be\s+shipped)\b"
    r"|\bwhat\s+did\s+(?:i|we)\s+(?:order|buy|purchase)\b"
    r"|\b(?:has|have|did|is|was)\s+(?:my|our)\s+(?:order|orders|package|parcel|shipment|delivery|refund)\b"
    r"|\b(?:show|list)\s+(?:me\s+)?(?:my|our)\s+(?:recent\s+|last\s+|latest\s+)?orders?\b"
    r"|\bmy\s+(?:recent|last|latest)\s+orders?\b",
    re.IGNORECASE,
)
_WORD = re.compile(r'[a-z]+')
# words an order-status question may use that the policy documents may not contain
STATUS_WORDS = frozenset("""
order orders ordered package packages parcel parcels shipment shipments delivery deliveries delivered
deliver refund refunds refunded purchase purchases purchased bought track tracking tracked status
arrive arrived arriving ship shipped shipping come coming get here placed recent last latest week
weeks month months day days yesterday today tonight tomorrow monday tuesday wednesday thursday friday
saturday sunday summarise summarize summary details detail show list tell about info update
already yet still where when what which whats wheres happened happening going through processed
approved progress number
""".split())


@dataclass(frozen=True)
class OrderRecords:
    text: str    # the delimited block for the prompt
    source: dict  # the citation shown with the answer (sources SSE event)
    empty: bool = False  # a customer with no orders at all


def references(question):
    """Order ids named in the question (AR-000123, ar 123), first MAX_REFERENCES, in order."""
    ids = []
    for match in _REFERENCE.finditer(question):
        order_id = int(match.group(1))
        if order_id > 0 and order_id not in ids:
            ids.append(order_id)
    return ids[:MAX_REFERENCES]


def is_order_question(question):
    return bool(references(question)) or bool(_ORDER_TALK.search(question))


def is_status_question(question):
    """An AR reference or a narrow order-status phrasing ("where is my order", "track my parcel")."""
    return bool(references(question)) or bool(_STATUS.search(question))


def off_topic_words(question, vocabulary):
    """Words that are not order-status words, stop words, or words of the policy documents
    ("capital", "france", "bitcoin"). Any of them -> don't answer from order records alone."""
    text = _REFERENCE.sub(' ', question.lower())
    return sorted({
        word for word in _WORD.findall(text)
        if len(word) > 2 and word not in STATUS_WORDS and word not in STOP_WORDS
        and word not in vocabulary.words and not vocabulary.is_word_form(word)
    })


def _clean(text):
    # names are data: no tag characters or line breaks that could fake the block's structure
    return re.sub(r'[<>\r\n]+', ' ', text or '').strip()[:200]


def _date(moment):
    return timezone.localdate(moment).isoformat() if moment else None


def _summary(order):
    dates = [('Placed', order.created_at), ('Confirmed', order.confirmed_at),
             ('Shipped', order.shipped_at), ('Delivered', order.delivered_at)]
    refunds = sorted(order.refunds.all(), key=lambda r: (r.created_at, r.refund_id))
    lines = [
        f'Order {order.reference}',
        f'- Status: {order.get_status_display()}',
        '- Dates: ' + '; '.join(f'{label} {_date(value)}' for label, value in dates if value),
        '- Items: ' + ('; '.join(f'{_clean(item.product.name)} x {item.quantity}' for item in order.items.all())
                       or 'none'),
        f'- Totals (CAD): subtotal {order.subtotal}, shipping {order.shipping_cost}, '
        f'tax {order.tax_amount}, total {order.total_amount}',
        '- Refunds: ' + ('; '.join(f'{r.reference} {status_label(r.status)}' for r in refunds) or 'none'),
    ]
    return '\n'.join(lines)


def _orders(queryset, limit=None):
    # fixed query count: orders, items, products, refunds
    queryset = queryset.prefetch_related('items__product', 'refunds').order_by('-created_at', '-order_id')
    return list(queryset[:limit] if limit else queryset)


def lookup(question, account):
    """OrderRecords for this question and account, or None when order records don't apply."""
    if account is None:
        return None
    wanted = references(question)
    if account.account_type == ROLE_CUSTOMER:
        if not is_order_question(question):
            return None
        mine = Order.objects.filter(account=account)
        title, scope = 'Your orders', ' on this account'
        if not wanted:
            orders = _orders(mine, MAX_RECENT_ORDERS)
            if not orders:
                return _records(title, ['This account has no orders.'], 'No orders', empty=True)
            return _records(title, ['Most recent orders on the signed-in customer\'s account, newest first:']
                            + [_summary(o) for o in orders], ', '.join(o.reference for o in orders))
        found = {o.pk: o for o in _orders(mine.filter(pk__in=wanted))}
    elif account.account_type in (ROLE_STAFF, ROLE_ADMIN):
        if not wanted:
            return None
        title, scope = 'Order records', ''
        found = {o.pk: o for o in _orders(Order.objects.filter(pk__in=wanted))}
    else:
        return None
    blocks = ['Orders the user asked about:']
    for order_id in wanted:
        order = found.get(order_id)
        reference = f'AR-{order_id:06d}'
        blocks.append(_summary(order) if order else f'{reference}: no order with this reference was found{scope}.')
    return _records(title, blocks, ', '.join(f'AR-{i:06d}' for i in wanted))


def _records(title, blocks, heading, empty=False):
    text = '<order_records>\n' + '\n\n'.join(blocks) + '\n</order_records>'
    return OrderRecords(text=text, source={'title': title, 'heading': heading, 'path': 'orders'}, empty=empty)
