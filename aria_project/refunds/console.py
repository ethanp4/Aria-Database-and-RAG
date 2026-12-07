"""Read-only queries for the back-office console (staff/admin only): the refund queue,
the Home figures and the refund-reason breakdown.

Sized for ~1M orders/month: every list is bounded (LIMIT/OFFSET with a page cap, never
a full COUNT(*)), counts are capped (COUNT over a LIMITed subquery) and the Home figures
are a handful of aggregates on indexed columns (status+created_at, decided_at, refunded_at).
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from django.db.models import Count, Q, Sum
from django.utils import timezone

from accounts.models import Account, Profile
from core.forms import parse_order_reference
from orders.models import Order

from .models import Refund

PER_PAGE = 25
MAX_PAGES = 40           # deeper than this: narrow the filters (OFFSET stays cheap)
COUNT_CAP = 1000         # "Showing 25 of 1,000+"
DECISION_PROMISE_HOURS = 48
WAIT_BUCKETS = (          # (label, from hours, to hours)
    ('Under 12 h', 0, 12),
    ('12–24 h', 12, 24),
    ('24–48 h', 24, 48),
    ('Over 48 h', 48, None),
)

SORTS = {
    'newest': ('-created_at', '-refund_id'),
    'oldest': ('created_at', 'refund_id'),
    'amount': ('-amount', '-refund_id'),
    'risk': ('-risk_score', 'created_at', 'refund_id'),
}
SORT_LABELS = {'newest': 'Newest first', 'oldest': 'Oldest first', 'amount': 'Largest amount',
               'risk': 'Highest risk'}

_REFUND_REF = re.compile(r'^\s*RF[\s-]*0*(\d{1,12})\s*$', re.IGNORECASE)
_ORDER_REF = re.compile(r'^\s*AR[\s-]*0*\d{1,12}\s*$', re.IGNORECASE)
_DIGITS = re.compile(r'^\s*0*(\d{1,12})\s*$')


def _day_start(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def _parse_date(value):
    try:
        return datetime.strptime((value or '').strip(), '%Y-%m-%d').date()
    except ValueError:
        return None


@dataclass
class QueueFilters:
    q: str = ''
    status: str = ''
    reason: str = ''
    risk: str = ''
    date_from: object = None
    date_to: object = None
    sort: str = 'newest'
    page: int = 1
    errors: list = field(default_factory=list)

    @classmethod
    def from_query(cls, params):
        f = cls(q=(params.get('q') or '').strip()[:100])
        if params.get('status') in Refund.Status.values:
            f.status = params['status']
        if params.get('reason') in Refund.Reason.values:
            f.reason = params['reason']
        if params.get('risk') in Refund.RiskLevel.values:
            f.risk = params['risk']
        for name in ('date_from', 'date_to'):
            raw = params.get(name)
            if raw:
                value = _parse_date(raw)
                if value is None:
                    f.errors.append('Use a date like 2026-12-01.')
                setattr(f, name, value)
        if f.date_from and f.date_to and f.date_from > f.date_to:
            f.errors.append('The start date is after the end date.')
            f.date_to = None
        f.sort = params.get('sort') if params.get('sort') in SORTS else 'newest'
        try:
            f.page = min(max(int(params.get('page', 1)), 1), MAX_PAGES)
        except (TypeError, ValueError):
            f.page = 1
        return f

    @property
    def active(self):
        return bool(self.q or self.status or self.reason or self.risk or self.date_from or self.date_to)


def search_q(text):
    """RF-000123 -> that refund; AR-000123 -> refunds on that order; bare digits -> either;
    anything else -> customer name or email (account profile or the order's contact)."""
    match = _REFUND_REF.match(text)
    if match:
        return Q(pk=int(match.group(1)))
    if _ORDER_REF.match(text):
        return Q(order_id=parse_order_reference(text))
    match = _DIGITS.match(text)
    if match:
        number = int(match.group(1))
        return Q(pk=number) | Q(order_id=number)
    # each part is a subquery answered by an index (trigram on the order contact columns and the
    # profile name/email, unique username), not a join of every refund to its order and profile
    words = text.split()
    name = Q()
    for word in words[:3]:
        name &= Q(first_name__icontains=word) | Q(last_name__icontains=word)
    orders = Order.objects.filter(Q(contact_email__icontains=text) | Q(contact_name__icontains=text))
    profiles = Profile.objects.filter(Q(email__icontains=text) | name)
    # usernames are stored lowercase (register, login and the seeders lowercase them)
    accounts = Account.objects.filter(username=text.lower())
    return (Q(order_id__in=orders.values('pk')) | Q(account_id__in=profiles.values('account_id'))
            | Q(account_id__in=accounts.values('pk')))


def queue_queryset(filters):
    qs = Refund.objects.select_related('order', 'account__profile')
    if filters.q:
        qs = qs.filter(search_q(filters.q))
    if filters.status:
        qs = qs.filter(status=filters.status)
    if filters.reason:
        qs = qs.filter(reason=filters.reason)
    if filters.risk:
        qs = qs.filter(risk_level=filters.risk)
    # range bounds on created_at itself so the index stays usable
    if filters.date_from:
        qs = qs.filter(created_at__gte=_day_start(filters.date_from))
    if filters.date_to:
        qs = qs.filter(created_at__lt=_day_start(filters.date_to + timedelta(days=1)))
    return qs.order_by(*SORTS[filters.sort])


def capped_count(qs, cap=None):
    """(count, capped): COUNT over at most cap+1 rows, never a full-table count."""
    cap = COUNT_CAP if cap is None else cap
    n = qs.order_by().values('pk')[:cap + 1].count()
    return min(n, cap), n > cap


def page_of(qs, page, per_page=PER_PAGE):
    """One page plus whether more rows follow it (fetches per_page + 1 rows)."""
    start = (page - 1) * per_page
    rows = list(qs[start:start + per_page + 1])
    return rows[:per_page], len(rows) > per_page


def customer_name(refund_or_order):
    account = getattr(refund_or_order, 'account', None)
    order = getattr(refund_or_order, 'order', refund_or_order)
    profile = getattr(account, 'profile', None) if account is not None else None
    if profile is not None:
        full = ' '.join(p for p in (profile.first_name, profile.last_name) if p)
        if full:
            return full
    if getattr(order, 'contact_name', ''):
        return order.contact_name
    return account.username if account is not None else 'Guest'


def customer_email(refund):
    account = refund.account
    profile = getattr(account, 'profile', None) if account is not None else None
    if profile is not None and profile.email:
        return profile.email
    return refund.order.contact_email or ''


def first_item_label(refund):
    items = list(refund.items.all())
    if not items:
        return ''
    name = items[0].order_item.product.name
    return f'{name} +{len(items) - 1} more' if len(items) > 1 else name


# --- Home ------------------------------------------------------------------------------------

def quarter_start(now):
    local = timezone.localtime(now)
    month = (local.month - 1) // 3 * 3 + 1
    return timezone.make_aware(datetime(local.year, month, 1)), (local.month - 1) // 3 + 1, local.year


def reason_breakdown(since):
    """Refunded money per reason since `since` (refunded_at index), largest first."""
    labels = dict(Refund.Reason.choices)
    rows = (Refund.objects.filter(status=Refund.Status.REFUNDED, refunded_at__gte=since)
            .values('reason').annotate(n=Count('pk'), total=Sum('amount')).order_by('-total'))
    rows = [{'reason': r['reason'], 'label': labels.get(r['reason'], r['reason']),
             'count': r['n'], 'total': r['total']} for r in rows]
    top = max((r['total'] for r in rows), default=0)
    for r in rows:
        r['pct'] = round(r['total'] / top * 100) if top else 0
    return {
        'rows': rows,
        'count': sum(r['count'] for r in rows),
        'total': sum((r['total'] for r in rows), 0),
    }


def home_stats(now=None):
    now = now or timezone.now()
    open_qs = Refund.objects.filter(status=Refund.Status.REQUESTED)
    bucket_filters = {}
    for i, (_, lo, hi) in enumerate(WAIT_BUCKETS):
        cond = Q(created_at__lte=now - timedelta(hours=lo))
        if hi is not None:
            cond &= Q(created_at__gt=now - timedelta(hours=hi))
        bucket_filters[f'b{i}'] = Count('pk', filter=cond)
    agg = open_qs.aggregate(
        open=Count('pk'),
        high=Count('pk', filter=Q(risk_level=Refund.RiskLevel.HIGH)),
        **bucket_filters,
    )
    total_open = agg['open']
    buckets = []
    for i, (label, _lo, _hi) in enumerate(WAIT_BUCKETS):
        n = agg[f'b{i}']
        buckets.append({'label': label, 'count': n, 'pct': (n / total_open * 100) if total_open else 0,
                        'level': i})

    today = _day_start(timezone.localdate(now))
    decided_today = Refund.objects.filter(decided_at__gte=today).count()
    q_start, q_number, q_year = quarter_start(now)
    reasons = reason_breakdown(q_start)

    oldest = open_qs.select_related('order', 'account__profile').order_by('created_at', 'refund_id').first()
    oldest_info = None
    if oldest is not None:
        hours = int((now - oldest.created_at).total_seconds() // 3600)
        left = DECISION_PROMISE_HOURS - hours
        oldest_info = {
            'refund': oldest, 'hours': hours, 'left': left, 'over': -left, 'overdue': left < 0,
            'gauge_pct': min(hours / DECISION_PROMISE_HOURS * 100, 100),
        }

    attention = list(open_qs.select_related('order', 'account__profile')
                     .order_by('-risk_score', 'created_at', 'refund_id')[:4])
    for r in attention:
        r.customer = customer_name(r)

    return {
        'awaiting': total_open,
        'high_risk': agg['high'],
        'decided_today': decided_today,
        'refunded_quarter': reasons['total'],
        'quarter_label': f'Q{q_number} {q_year}',
        'buckets': buckets,
        'oldest': oldest_info,
        'attention': attention,
        'reasons': reasons,
        'promise_hours': DECISION_PROMISE_HOURS,
    }
