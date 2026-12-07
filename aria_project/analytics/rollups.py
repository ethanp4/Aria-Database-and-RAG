"""Daily rollups for the analytics tabs (orders and product sales per day), so a 12-month view
reads ~365 small rows per region/product instead of every order (sized for 1M orders/month).

Tables (analytics/models.py):
  analytics_daily_orders    day x ship country x region: paid orders, revenue, collected,
                            declined and out-of-stock attempts (every order status the tabs use)
  analytics_daily_products  day x ship country x product: units and revenue of paid orders
  analytics_daily_shipping  day x ship country x carrier x whole hours: orders shipped that day
                            by payment-to-shipping time, orders delivered that day by transit time
  analytics_daily_customers day x ship country x signed-in customer: paid orders, sign-up time
  analytics_daily_status    day created x ship country x status: orders, as of the last refresh
  analytics_rollup_state    the contiguous range of days the rollup rows cover

`manage.py refresh_analytics_rollups` builds them (docs/performance-and-scale.md, "Scheduling").
Days are calendar days in the site timezone (TruncDate, same as the raw queries). Only complete
days are rolled up; today and any day outside the covered range is read from the raw tables, so
a missed refresh makes the tabs slower, never wrong, except for the status snapshot below. Orders
only change between "paid" and
"not paid" while their checkout runs (seconds), so a day's rows are final once it is over;
the refresh still recomputes the last few days to absorb late writes. Shipping rows are keyed by
the day the order shipped (or was delivered), which is also final once that day is over: an order
is shipped once and delivered once.

Order statuses are the exception: an order keeps moving (confirmed -> shipped -> refunded) for
weeks after the day it was placed, and in production shipped orders stay SHIPPED. So the status
rollup is a snapshot: every refresh re-counts the last STATUS_RECHECK_DAYS days (refunds come
within the 30-day return window after delivery, well inside 90 days), and the Operations pipeline
reads the last STATUS_LIVE_DAYS days (where most changes happen) live from orders. Staleness
bound: orders placed in the last STATUS_LIVE_DAYS days are exact; older ones are as of the last
refresh (at most a day old with the daily job); a change to an order older than
STATUS_RECHECK_DAYS shows only after `--rebuild`.
"""
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, F, Func, IntegerField, Min, Q, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from orders.models import Order, OrderItem

from .common import PAID_STATUSES
from .models import (DailyCustomerRollup, DailyOrderRollup, DailyProductRollup, DailyShippingRollup,
                     DailyStatusRollup, RollupState)

STATE_KEY = 'daily'
BATCH = 2000
STATUS_RECHECK_DAYS = 90
STATUS_LIVE_DAYS = 3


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


def refreshed_at():
    """When the rollups were last refreshed, or None (disabled or never built). The Operations
    tab shows it next to the status snapshot, so a stopped nightly job is visible."""
    if not getattr(settings, 'ARIA_ANALYTICS_ROLLUPS', True):
        return None
    state = RollupState.objects.filter(key=STATE_KEY).values('first_day', 'refreshed_at').first()
    return state['refreshed_at'] if state and state['first_day'] else None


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


# --- hourly histograms (Operations tab) ------------------------------------------------------

def whole_hours(later, earlier):
    """Whole hours from `earlier` to `later` (floored): the histogram bucket of a duration."""
    return Func(F(later), F(earlier), arg_joiner=' - ', output_field=IntegerField(),
                template='FLOOR(EXTRACT(EPOCH FROM (%(expressions)s)) / 3600)::integer')


def hist_add(hist, hours, n):
    if n:
        hist[hours] = hist.get(hours, 0) + n


def hist_median(hist):
    """Median of a {whole hours: count} histogram, in hours: linear interpolation inside the hour
    that holds the middle order (orders spread evenly over their hour). None when empty. Within
    an hour of the exact median, and in practice far closer once an hour holds many orders."""
    n = sum(hist.values())
    if not n:
        return None
    half, before = n / 2, 0
    for hours in sorted(hist):
        count = hist[hours]
        if count and before + count >= half:
            return hours + (half - before) / count
        before += count
    return None  # unreachable


def hist_count(hist, lo=None, hi=None):
    """Orders in [lo, hi) whole hours (None = unbounded)."""
    return sum(c for h, c in hist.items() if (lo is None or h >= lo) and (hi is None or h < hi))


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


def _shipping_rows(first, last):
    """Shipped orders by shipped day and delivered orders by delivered day, merged on
    (day, country, carrier, hours); a few hundred rows a day whatever the order volume."""
    start, end = day_start(first), day_start(last + timedelta(days=1))
    rows = {}
    shipped = (Order.objects.filter(shipped_at__gte=start, shipped_at__lt=end, confirmed_at__isnull=False)
               .annotate(day=TruncDate('shipped_at'), hours=whole_hours('shipped_at', 'confirmed_at'))
               .values('day', 'ship_country', 'carrier_id', 'hours').annotate(n=Count('pk')).order_by())
    delivered = (Order.objects.filter(delivered_at__gte=start, delivered_at__lt=end, shipped_at__isnull=False,
                                      confirmed_at__isnull=False)
                 .annotate(day=TruncDate('delivered_at'), hours=whole_hours('delivered_at', 'shipped_at'))
                 .values('day', 'ship_country', 'carrier_id', 'hours').annotate(n=Count('pk')).order_by())
    for field, qs in (('shipped', shipped), ('delivered', delivered)):
        for r in qs.iterator(chunk_size=BATCH):
            key = (r['day'], r['ship_country'], r['carrier_id'], r['hours'])
            row = rows.get(key)
            if row is None:
                row = rows[key] = DailyShippingRollup(day=key[0], ship_country=key[1], carrier_id=key[2],
                                                      hours=key[3])
            setattr(row, field, r['n'])
    return iter(rows.values())


def _status_rows(first, last):
    qs = (Order.objects.filter(created_at__gte=day_start(first), created_at__lt=day_start(last + timedelta(days=1)))
          .annotate(day=TruncDate('created_at')).values('day', 'ship_country', 'status')
          .annotate(orders=Count('pk')).order_by())
    return (DailyStatusRollup(**r) for r in qs.iterator(chunk_size=BATCH))


def _insert_customers(first, last):
    """INSERT ... SELECT: one row per customer per day can run to millions on a rebuild, so the
    rows never pass through Python. Returns the row count."""
    qs = (Order.objects.filter(status__in=PAID_STATUSES, account__isnull=False,
                               created_at__gte=day_start(first), created_at__lt=day_start(last + timedelta(days=1)))
          .annotate(day=TruncDate('created_at'))
          .values('day', 'ship_country', 'account_id')
          .annotate(n=Count('pk'), joined=Min('account__created_at'))
          .order_by())
    sql, params = qs.query.sql_with_params()
    table = DailyCustomerRollup._meta.db_table
    with connection.cursor() as cursor:
        # bandit B608 false positive: table is the model's own name, sql a Django-compiled queryset
        cursor.execute(f'INSERT INTO {table} (day, ship_country, account_id, orders, joined) '  # nosec B608
                       f'SELECT s.day, s.ship_country, s.account_id, s.n, s.joined FROM ({sql}) s', params)
        return cursor.rowcount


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
    The status rollup is re-counted further back, the last STATUS_RECHECK_DAYS days (module doc).
    Returns (first_day, last_day, order_rows, product_rows, shipping_rows, customer_rows,
    status_rows) or None when there is nothing to do."""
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
        tables = (DailyOrderRollup, DailyProductRollup, DailyShippingRollup, DailyCustomerRollup)
        if full:
            for model in tables + (DailyStatusRollup,):
                model.objects.all().delete()
            state.first_day = first
            status_first = first
        else:
            for model in tables:
                model.objects.filter(day__gte=first).delete()
            status_first = max(state.first_day, min(first, last - timedelta(days=STATUS_RECHECK_DAYS - 1)))
            DailyStatusRollup.objects.filter(day__gte=status_first).delete()
        orders = _bulk(DailyOrderRollup, _order_rows(first, last))
        products = _bulk(DailyProductRollup, _product_rows(first, last))
        shipping = _bulk(DailyShippingRollup, _shipping_rows(first, last))
        customers = _insert_customers(first, last)
        statuses = _bulk(DailyStatusRollup, _status_rows(status_first, last))
        state.last_day = last
        state.refreshed_at = timezone.now()
        state.save()
    return first, last, orders, products, shipping, customers, statuses
