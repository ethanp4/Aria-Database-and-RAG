"""Daily rollups for the analytics tabs (orders and product sales per day), so a 12-month view
reads ~365 small rows per region/product instead of every order (sized for 1M orders/month).

Tables (analytics/models.py):
  analytics_daily_orders    day x ship country x region: paid orders, revenue, collected,
                            declined and out-of-stock attempts (every order status the tabs use)
  analytics_daily_products  day x ship country x product: units and revenue of paid orders
  analytics_rollup_state    the contiguous range of days the rollup rows cover

`manage.py refresh_analytics_rollups` builds them (docs/performance-and-scale.md, "Scheduling").
Days are calendar days in the site timezone (TruncDate, same as the raw queries). Only complete
days are rolled up; today and any day outside the covered range is read from the raw tables, so
a missed refresh makes the tabs slower, never wrong. Orders only change between "paid" and
"not paid" while their checkout runs (seconds), so a day's rows are final once it is over;
the refresh still recomputes the last few days to absorb late writes.
"""
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Count, F, Min, Q, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from orders.models import Order, OrderItem

from .common import PAID_STATUSES
from .models import DailyOrderRollup, DailyProductRollup, RollupState

STATE_KEY = 'daily'
BATCH = 2000


def day_start(day):
    """Start of a calendar day (site timezone) as an aware datetime."""
    return timezone.make_aware(datetime.combine(day, time.min))


@dataclass(frozen=True)
class Split:
    """A [start, end) range cut into whole rollup days [first, last] plus raw remainders."""
    first: object = None
    last: object = None
    raw: tuple = ()

    @property
    def has_days(self):
        return self.first is not None


def coverage(f=None):
    """(first_day, last_day) the rollups cover, or None (disabled or never built). Cached on the
    filters object so one tab build looks it up once."""
    if f is not None and hasattr(f, '_rollup_coverage'):
        return f._rollup_coverage
    result = None
    if getattr(settings, 'ARIA_ANALYTICS_ROLLUPS', True):
        state = RollupState.objects.filter(key=STATE_KEY).values('first_day', 'last_day').first()
        if state and state['first_day'] and state['last_day']:
            result = (state['first_day'], state['last_day'])
    if f is not None:
        f._rollup_coverage = result
    return result


def split(start, end, covered):
    """Whole days of [start, end) inside the covered range come from the rollups; the rest
    (a partial first day, today, days outside the coverage) from the raw tables."""
    if covered is None or start >= end:
        return Split(raw=((start, end),))
    first = timezone.localtime(start).date()
    if day_start(first) < start:
        first += timedelta(days=1)
    last = timezone.localtime(end).date() - timedelta(days=1)  # last day that ends by `end`
    first, last = max(first, covered[0]), min(last, covered[1])
    if first > last:
        return Split(raw=((start, end),))
    raw = []
    if start < day_start(first):
        raw.append((start, day_start(first)))
    if day_start(last + timedelta(days=1)) < end:
        raw.append((day_start(last + timedelta(days=1)), end))
    return Split(first, last, tuple(raw))


def raw_q(parts, field_name):
    q = Q()
    for a, b in parts.raw:
        q |= Q(**{f'{field_name}__gte': a, f'{field_name}__lt': b})
    return q


def day_q(parts):
    return Q(day__gte=parts.first, day__lte=parts.last)


# --- building ------------------------------------------------------------------------------

def _order_rows(first, last):
    paid = Q(status__in=PAID_STATUSES)
    qs = (Order.objects.filter(created_at__gte=day_start(first), created_at__lt=day_start(last + timedelta(days=1)))
          .annotate(day=TruncDate('created_at'))
          .values('day', 'ship_country', 'ship_region')
          .annotate(paid=Count('pk', filter=paid),
                    revenue=Sum(F('subtotal') + F('shipping_cost'), filter=paid, default=0),
                    collected=Sum('total_amount', filter=paid, default=0),
                    declined=Count('pk', filter=Q(status=Order.Status.PAYMENT_FAILED)),
                    oos=Count('pk', filter=Q(status=Order.Status.OUT_OF_STOCK)))
          .order_by())
    return (DailyOrderRollup(**r) for r in qs.iterator(chunk_size=BATCH))


def _product_rows(first, last):
    qs = (OrderItem.objects.filter(order__status__in=PAID_STATUSES,
                                   order__created_at__gte=day_start(first),
                                   order__created_at__lt=day_start(last + timedelta(days=1)))
          .annotate(day=TruncDate('order__created_at'))
          .values('day', 'product_id', ship_country=F('order__ship_country'))
          .annotate(units=Sum('quantity'), revenue=Sum('line_total'))
          .order_by())
    return (DailyProductRollup(**r) for r in qs.iterator(chunk_size=BATCH))


def _bulk(model, rows):
    batch, n = [], 0
    for row in rows:
        batch.append(row)
        if len(batch) >= BATCH:
            model.objects.bulk_create(batch)
            n, batch = n + len(batch), []
    if batch:
        model.objects.bulk_create(batch)
        n += len(batch)
    return n


def refresh(days=3, rebuild=False, today=None):
    """Recompute the rollup rows for the last `days` complete days (and any gap since the last
    run), or every day with orders when `rebuild` or never built. Idempotent: the days are
    deleted and re-inserted in one transaction, under a row lock so two runs can't interleave.
    Returns (first_day, last_day, order_rows, product_rows) or None when there is nothing to do."""
    today = today or timezone.localdate()
    last = today - timedelta(days=1)
    with transaction.atomic():
        state, _ = RollupState.objects.select_for_update().get_or_create(key=STATE_KEY)
        full = rebuild or state.first_day is None or state.last_day is None
        if full:
            oldest = Order.objects.aggregate(first=Min('created_at'))['first']
            if oldest is None:
                return None
            first = timezone.localtime(oldest).date()
        else:
            # the last `days` days, reaching back to the day after the previous run if it was longer ago
            first = min(last - timedelta(days=max(days, 1) - 1), state.last_day + timedelta(days=1))
            first = max(first, state.first_day)
        if first > last:
            return None
        if full:
            DailyOrderRollup.objects.all().delete()
            DailyProductRollup.objects.all().delete()
            state.first_day = first
        else:
            DailyOrderRollup.objects.filter(day__gte=first).delete()
            DailyProductRollup.objects.filter(day__gte=first).delete()
        orders = _bulk(DailyOrderRollup, _order_rows(first, last))
        products = _bulk(DailyProductRollup, _product_rows(first, last))
        state.last_day = last
        state.refreshed_at = timezone.now()
        state.save()
    return first, last, orders, products
