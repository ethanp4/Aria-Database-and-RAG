"""Bounded, index-backed aggregate queries shared by the analytics tabs.

Windows are ranges on indexed timestamp columns (orders.created_at, refunds.created_at/
decided_at/refunded_at, orders.shipped_at); groupings return at most one row per day, product,
region, status or carrier, never per order. Order, product-sales, shipping and customer figures
read whole days from the daily rollups (analytics/rollups.py) and only the rest (today, partial
days, uncovered days) from the raw orders, so a 12-month tab stays fast at 1M orders/month; each
such function is one query per source (rollup, raw) plus a product lookup where it names products.
"""
from datetime import timedelta

from django.conf import settings
from django.db import connection
from django.db.models import Count, F, Min, OuterRef, Q, Subquery, Sum, Window
from django.db.models.functions import TruncDate
from django.utils import timezone

from orders.models import Order, OrderItem
from payments.models import Payment
from products.models import Product
from refunds.models import DuplicateRefundFlag, Refund

from . import rollups
from .common import PAID_STATUSES
from .models import (DailyCustomerRollup, DailyOrderRollup, DailyProductRollup, DailyShippingRollup,
                     DailyStatusRollup)

SLOW_DAYS = 60


def _country(qs, f, prefix=''):
    code = f.country_code
    return qs.filter(**{f'{prefix}ship_country': code}) if code else qs


def _either(windows, field_name):
    q = Q()
    for w in windows:
        if w is not None:
            q |= w.q(field_name)
    return q


_DAY_KEYS = ('paid', 'revenue', 'collected', 'declined', 'oos')


def orders_by_day(f, windows):
    """[{date: {...}} per window, in the order given (None for a None window)] for the orders created
    in each window: paid count, revenue (items + shipping charged, excl. tax), collected (incl. tax),
    declined / out-of-stock attempts. Whole covered days come from the daily rollup, the rest
    (today, partial days) from orders. Each window is aggregated on its own (filtered sums, one
    query per source for all windows), so windows may overlap: a comparison that ends at the
    current time of day (filters.Filters, B-M1) counts its last day up to that time only, while the
    same day can be whole in another window (YTD from mid-year, 12 months across a Feb 29)."""
    covered = rollups.coverage(f)
    unique = {(w.start, w.end): w for w in windows if w is not None}   # "yoy" is also last_year
    keys = list(unique)
    parts = [rollups.split(w.start, w.end, covered) for w in unique.values()]
    per = [{} for _ in keys]
    rolled, aggs = Q(), {}
    for i, p in enumerate(parts):
        if p.has_days:
            q = rollups.day_q(p)
            rolled |= q
            for k in _DAY_KEYS:
                aggs[f'{k}_{i}'] = Sum(k, filter=q)
    if aggs:
        for r in _country(DailyOrderRollup.objects.filter(rolled), f).values('day').annotate(**aggs).order_by():
            for i in range(len(parts)):
                if r.get(f'paid_{i}') is None:  # no rollup row of this window on that day
                    continue
                row = {'day': r['day'], **{k: r[f'{k}_{i}'] for k in _DAY_KEYS}}
                if not row['paid']:  # same as the raw query: no paid order, no money figures
                    row['revenue'] = row['collected'] = None
                per[i][r['day']] = row
    paid, raw, aggs = Q(status__in=PAID_STATUSES), Q(), {}
    for i, p in enumerate(parts):
        q = rollups.raw_q(p, 'created_at')
        if q:
            raw |= q
            aggs.update({f'n_{i}': Count('pk', filter=q), f'paid_{i}': Count('pk', filter=q & paid),
                         f'revenue_{i}': Sum(F('subtotal') + F('shipping_cost'), filter=q & paid),
                         f'collected_{i}': Sum('total_amount', filter=q & paid),
                         f'declined_{i}': Count('pk', filter=q & Q(status=Order.Status.PAYMENT_FAILED)),
                         f'oos_{i}': Count('pk', filter=q & Q(status=Order.Status.OUT_OF_STOCK))})
    if aggs:
        qs = _country(Order.objects.filter(raw), f).annotate(day=TruncDate('created_at'))
        for r in qs.values('day').annotate(**aggs).order_by():
            for i in range(len(parts)):
                if r.get(f'n_{i}'):  # this window has orders on that day
                    per[i][r['day']] = {'day': r['day'], **{k: r[f'{k}_{i}'] for k in _DAY_KEYS}}
    by_key = dict(zip(keys, per, strict=True))
    return [None if w is None else by_key[(w.start, w.end)] for w in windows]


def days_with_orders(f, windows):
    """[count of distinct days with a paid order in each window] (at most one row per day)."""
    windows = [w for w in windows if w is not None]
    if not windows:
        return []
    covered = rollups.coverage(f)
    parts = [rollups.split(w.start, w.end, covered) for w in windows]
    days = set()
    rolled = Q()
    for p in parts:
        if p.has_days:
            rolled |= rollups.day_q(p)
    if rolled:
        days |= set(_country(DailyOrderRollup.objects.filter(rolled, paid__gt=0), f)
                    .values_list('day', flat=True).distinct().order_by())
    raw = Q()
    for p in parts:
        raw |= rollups.raw_q(p, 'created_at')
    if raw:
        qs = _country(Order.objects.filter(status__in=PAID_STATUSES).filter(raw), f)
        days |= set(qs.annotate(day=TruncDate('created_at')).values_list('day', flat=True).distinct().order_by())
    return [sum(1 for d in days if w.first_day <= d <= w.last_day) for w in windows]


def _add(total, key, value):
    if value is not None:
        total[key] = (total.get(key) or 0) + value


def _product_sums(f, named):
    """{product_id: {units_<name>, rev_<name>}} for named windows [(name, start, end)], paid
    orders: whole covered days from the product rollup, the rest from order lines."""
    covered = rollups.coverage(f)
    parts = {name: rollups.split(start, end, covered) for name, start, end in named}
    totals = {}
    aggs = {}
    for name, p in parts.items():
        if p.has_days:
            q = rollups.day_q(p)
            aggs[f'units_{name}'] = Sum('units', filter=q)
            aggs[f'rev_{name}'] = Sum('revenue', filter=q)
    if aggs:
        rolled = Q()
        for p in parts.values():
            if p.has_days:
                rolled |= rollups.day_q(p)
        for r in _country(DailyProductRollup.objects.filter(rolled), f).values('product_id').annotate(**aggs).order_by():
            row = totals.setdefault(r.pop('product_id'), {})
            for key, value in r.items():
                _add(row, key, value)
    aggs, raw = {}, Q()
    for name, p in parts.items():
        q = rollups.raw_q(p, 'order__created_at')
        if q:
            raw |= q
            aggs[f'units_{name}'] = Sum('quantity', filter=q)
            aggs[f'rev_{name}'] = Sum('line_total', filter=q)
    if aggs:
        qs = _country(OrderItem.objects.filter(order__status__in=PAID_STATUSES).filter(raw), f, 'order__')
        for r in qs.values('product_id').annotate(**aggs).order_by():
            row = totals.setdefault(r.pop('product_id'), {})
            for key, value in r.items():
                _add(row, key, value)
    return totals


def items_by_product(f):
    """Per product: units / revenue / cost of goods in the current and comparison windows
    (paid orders only). At most one row per product in the catalogue. Cost of goods is units x
    the product's current cost, as before."""
    named = [(name, w.start, w.end) for name, w in (('cur', f.current), ('cmp', f.comparison)) if w is not None]
    totals = _product_sums(f, named)
    products = (Product.objects.filter(pk__in=totals)
                .values('product_id', 'name', 'sku', 'category_id', 'category__name', 'cost', 'unit_price',
                        'stock_quantity', 'reorder_level', 'is_active'))
    rows = []
    for p in products:
        sums = totals[p['product_id']]
        row = {'product_id': p['product_id'], 'product__name': p['name'], 'product__sku': p['sku'],
               'product__category_id': p['category_id'], 'product__category__name': p['category__name'],
               'product__cost': p['cost'], 'product__unit_price': p['unit_price'],
               'product__stock_quantity': p['stock_quantity'], 'product__reorder_level': p['reorder_level'],
               'product__is_active': p['is_active']}
        for name, _, _ in named:
            units = sums.get(f'units_{name}')
            row[f'units_{name}'] = units
            row[f'rev_{name}'] = sums.get(f'rev_{name}')
            row[f'cost_{name}'] = None if units is None else units * p['cost']
        rows.append(row)
    return rows


def sales_and_cost(f):
    """{'rev', 'cost'}: revenue (line totals) and cost of goods (units x current product cost) of
    paid orders in the current window; None when nothing sold."""
    parts = rollups.split(f.current.start, f.current.end, rollups.coverage(f))
    result = {}
    if parts.has_days:
        for key, value in (_country(DailyProductRollup.objects.filter(rollups.day_q(parts)), f)
                           .aggregate(rev=Sum('revenue'), cost=Sum(F('units') * F('product__cost'))).items()):
            _add(result, key, value)
    if parts.raw:
        qs = _country(OrderItem.objects.filter(order__status__in=PAID_STATUSES)
                      .filter(rollups.raw_q(parts, 'order__created_at')), f, 'order__')
        for key, value in qs.aggregate(rev=Sum('line_total'), cost=Sum(F('quantity') * F('product__cost'))).items():
            _add(result, key, value)
    return {'rev': result.get('rev'), 'cost': result.get('cost')}


def velocity(f, since, until):
    """{product_id: {name, units_28, units_cur}}: units sold since `since` (sales velocity) and
    in the current window, paid orders only, one row per product sold."""
    cur = f.current
    totals = _product_sums(f, [('28', since, until), ('cur', cur.start, min(cur.end, until))])
    names = dict(Product.objects.filter(pk__in=totals).values_list('product_id', 'name'))
    return {pid: {'id': pid, 'name': names[pid], 'units_28': sums.get('units_28') or 0,
                  'units_cur': sums.get('units_cur') or 0}
            for pid, sums in totals.items() if pid in names}


def low_stock(limit):
    """Active products at or below their reorder point, emptiest first (bounded)."""
    return list(Product.objects.filter(is_active=True, stock_quantity__lte=F('reorder_level'))
                .order_by('stock_quantity', 'name', 'pk')
                .values('product_id', 'name', 'sku', 'stock_quantity', 'reorder_level',
                        'category__name')[:limit])


def stock_summary(since):
    return Product.objects.filter(is_active=True).aggregate(
        active=Count('pk'),
        out=Count('pk', filter=Q(stock_quantity=0)),
        low=Count('pk', filter=Q(stock_quantity__gt=0, stock_quantity__lte=F('reorder_level'))),
        value=Sum(F('stock_quantity') * F('cost')),
        on_hand=Sum('stock_quantity'),
        no_cost=Count('pk', filter=Q(cost=0)),
        new=Count('pk', filter=Q(created_at__gte=since)),
    )


def slow_movers(now, limit):
    """Active, in-stock products with no paid sale in SLOW_DAYS days, most money tied up
    first, plus the total count and value (window functions: one query). The last sale is
    the newest order id per product (idx_order_items_product_order, LIMIT 1 per product)."""
    since = now - timedelta(days=SLOW_DAYS)
    last_sold = Subquery(
        OrderItem.objects.filter(product=OuterRef('pk'), order__status__in=PAID_STATUSES)
        .order_by('-order_id').values('order__created_at')[:1])
    tied = F('stock_quantity') * F('cost')
    rows = list(
        Product.objects.filter(is_active=True, stock_quantity__gt=0)
        .annotate(last_sold=last_sold)
        .filter(Q(last_sold__isnull=True) | Q(last_sold__lt=since))
        .annotate(tied=tied, total=Window(Count('pk')), tied_total=Window(Sum(tied)))
        .order_by('-tied', 'name', 'pk')
        .values('product_id', 'name', 'sku', 'stock_quantity', 'cost', 'unit_price', 'last_sold',
                'tied', 'total', 'tied_total')[:limit])
    return {
        'rows': rows,
        'count': rows[0]['total'] if rows else 0,
        'tied': rows[0]['tied_total'] if rows else 0,
    }


def customers(f):
    """Signed-in customers with a paid order in the window: active, new (account created in
    the window) and repeat (2+ orders). One query: per-customer rows of the whole covered days
    (daily customer rollup) and of the raw rest (orders), unioned and grouped by customer in SQL
    so a customer who bought on both sides counts once."""
    cur = f.current
    parts = rollups.split(cur.start, cur.end, rollups.coverage(f))
    branches = []
    if parts.has_days:
        branches.append(_country(DailyCustomerRollup.objects.filter(rollups.day_q(parts)), f)
                        .values('account_id').annotate(n=Sum('orders'), joined=Min('joined')).order_by())
    if parts.raw:
        branches.append(_country(Order.objects.filter(status__in=PAID_STATUSES, account__isnull=False)
                                 .filter(rollups.raw_q(parts, 'created_at')), f)
                        .values('account_id').annotate(n=Count('pk'), joined=Min('account__created_at'))
                        .order_by())
    if not branches:  # an empty window
        return {'active': 0, 'repeat': 0, 'new': 0}
    sqls, params = [], []
    for qs in branches:  # each selects (account_id, n, joined) in that order
        sql, p = qs.query.sql_with_params()
        sqls.append(f'({sql})')
        params.extend(p)
    with connection.cursor() as cursor:
        cursor.execute(
            # bandit B608 false positive: the inserted SQL is Django-compiled querysets; values are bound
            'SELECT COUNT(*), COUNT(*) FILTER (WHERE s.n >= 2), COUNT(*) FILTER (WHERE s.joined >= %s) '  # nosec B608
            'FROM (SELECT u.account_id, SUM(u.n) AS n, MIN(u.joined) AS joined '
            f'FROM ({" UNION ALL ".join(sqls)}) u GROUP BY u.account_id) s',
            [cur.start, *params])
        active, repeat, new = cursor.fetchone()
    return {'active': active, 'repeat': repeat, 'new': new}


def orders_by_status(f):
    """{status: n} for orders created in the current window, by their status now. Whole covered
    days older than the last STATUS_LIVE_DAYS come from the daily status rollup (as of the last
    refresh, rollups.py); those recent days, today and uncovered days are counted from orders.
    Two queries; neither grows with the period's order volume beyond the live days."""
    cur = f.current
    covered = rollups.coverage(f)
    if covered is not None:
        live_from = timezone.localdate(f.now) - timedelta(days=rollups.STATUS_LIVE_DAYS)
        covered = (covered[0], min(covered[1], live_from - timedelta(days=1)))
        if covered[0] > covered[1]:
            covered = None
    parts = rollups.split(cur.start, cur.end, covered)
    result = {}
    if parts.has_days:
        for r in (_country(DailyStatusRollup.objects.filter(rollups.day_q(parts)), f)
                  .values('status').annotate(n=Sum('orders')).order_by()):
            result[r['status']] = result.get(r['status'], 0) + r['n']
    if parts.raw:
        for r in (_country(Order.objects.filter(rollups.raw_q(parts, 'created_at')), f)
                  .values('status').annotate(n=Count('pk')).order_by()):
            result[r['status']] = result.get(r['status'], 0) + r['n']
    return {status: n for status, n in result.items() if n}


def shipping(f):
    """Hourly histograms for the Operations tab ({whole hours: orders}):
    cur / cmp            orders shipped in the current / comparison window, by payment-to-ship time
    carrier_ship         the same for the current window per carrier name (None: no carrier)
    carrier_transit      orders delivered in the current window per carrier, by transit time
    per_day              {day: {n, late}} orders shipped per day in the current window; late =
                         ANALYTICS_SHIP_TARGET_HOURS or more after payment
    Covered whole days from the shipping rollup (2 queries), the rest from orders (up to 3)."""
    target = settings.ANALYTICS_SHIP_TARGET_HOURS
    covered = rollups.coverage(f)
    named = [(name, rollups.split(w.start, w.end, covered))
             for name, w in (('cur', f.current), ('cmp', f.comparison)) if w is not None]
    pc = named[0][1]
    out = {'cur': {}, 'cmp': {} if len(named) > 1 else None, 'carrier_ship': {}, 'carrier_transit': {},
           'per_day': {}}

    def collect(rows):
        for r in rows:
            name, hours = r['carrier__name'], r['hours']
            for window, _ in named:
                rollups.hist_add(out[window], hours, r.get(f'ship_{window}'))
            rollups.hist_add(out['carrier_ship'].setdefault(name, {}), hours, r.get('ship_cur'))
            rollups.hist_add(out['carrier_transit'].setdefault(name, {}), hours, r.get('dlv_cur'))

    def add_days(rows):
        for r in rows:
            if not r['n']:  # a rollup row with deliveries only
                continue
            day = out['per_day'].setdefault(r['day'], {'n': 0, 'late': 0})
            day['n'] += r['n'] or 0
            day['late'] += r['late'] or 0

    # rollup: whole covered days
    aggs, rolled = {}, Q()
    for window, p in named:
        if p.has_days:
            rolled |= rollups.day_q(p)
            aggs[f'ship_{window}'] = Sum('shipped', filter=rollups.day_q(p))
    if pc.has_days:
        aggs['dlv_cur'] = Sum('delivered', filter=rollups.day_q(pc))
    if aggs:
        base = _country(DailyShippingRollup.objects.all(), f)
        collect(base.filter(rolled).values('carrier__name', 'hours').annotate(**aggs).order_by())
        if pc.has_days:
            add_days(base.filter(rollups.day_q(pc)).values('day')
                     .annotate(n=Sum('shipped'), late=Sum('shipped', filter=Q(hours__gte=target))).order_by())

    # raw: today, partial days, uncovered days
    orders = _country(Order.objects.filter(confirmed_at__isnull=False), f)
    aggs, raw = {}, Q()
    for window, p in named:
        q = rollups.raw_q(p, 'shipped_at')
        if q:
            raw |= q
            aggs[f'ship_{window}'] = Count('pk', filter=q)
    if aggs:
        shipped = orders.filter(raw).annotate(hours=rollups.whole_hours('shipped_at', 'confirmed_at'))
        collect(shipped.values('carrier__name', 'hours').annotate(**aggs).order_by())
        cur_raw = rollups.raw_q(pc, 'shipped_at')
        if cur_raw:
            add_days(shipped.filter(cur_raw).annotate(day=TruncDate('shipped_at')).values('day')
                     .annotate(n=Count('pk'), late=Count('pk', filter=Q(hours__gte=target))).order_by())
    cur_raw = rollups.raw_q(pc, 'delivered_at')
    if cur_raw:
        collect(orders.filter(cur_raw, shipped_at__isnull=False)
                .annotate(hours=rollups.whole_hours('delivered_at', 'shipped_at'))
                .values('carrier__name', 'hours').annotate(dlv_cur=Count('pk')).order_by())
    out['carrier_ship'] = {k: v for k, v in out['carrier_ship'].items() if v}
    out['carrier_transit'] = {k: v for k, v in out['carrier_transit'].items() if v}
    return out


def refund_money_and_open(f, now):
    """Refunded money excl. tax (current/comparison, by refunded_at), open-queue counts and
    declined payouts (money owed that only an admin can resolve: not filtered by country, like
    the Payment follow-ups page it links to)."""
    cur, cmp = f.current, f.comparison
    money = Q(status=Refund.Status.REFUNDED) & _either((cur, cmp), 'refunded_at')
    code = f.country_code
    country = Q(order__ship_country=code) if code else Q()
    value = F('items__amount') - F('items__tax_amount')
    aggs = {
        'refunded_cur': Sum(value, filter=Q(status=Refund.Status.REFUNDED) & cur.q('refunded_at') & country),
        # the open queue follows the country filter too (by the order's ship country)
        'open': Count('pk', distinct=True, filter=Q(status=Refund.Status.REQUESTED) & country),
        'open_high_late': Count('pk', distinct=True, filter=Q(
            status=Refund.Status.REQUESTED, risk_level=Refund.RiskLevel.HIGH,
            created_at__lt=now - timedelta(hours=24)) & country),
        'payout_declined': Count('pk', distinct=True, filter=Q(status=Refund.Status.PAYOUT_DECLINED)),
        'oldest_high': Min('created_at', filter=Q(status=Refund.Status.REQUESTED,
                                                  risk_level=Refund.RiskLevel.HIGH) & country),
    }
    if cmp is not None:
        aggs['refunded_cmp'] = Sum(value, filter=Q(status=Refund.Status.REFUNDED)
                                   & cmp.q('refunded_at') & country)
    return Refund.objects.filter(
        money | Q(status__in=[Refund.Status.REQUESTED, Refund.Status.PAYOUT_DECLINED])).aggregate(**aggs)


def unreleased_holds():
    """Payments whose authorization release failed and that nobody has reconciled yet (the
    "Authorization not released" list on the Payment follow-ups page)."""
    return Payment.objects.filter(status=Payment.Status.VOID_FAILED, reconciled_at__isnull=True).count()


def open_flags():
    return DuplicateRefundFlag.objects.filter(reviewed=False).aggregate(
        n=Count('pk'), amount=Sum('matched_refund__amount'))


def regions(f):
    """Paid orders and revenue per ship country/region in the current window, largest first."""
    cur = f.current
    parts = rollups.split(cur.start, cur.end, rollups.coverage(f))
    totals = {}
    if parts.has_days:
        rows = (_country(DailyOrderRollup.objects.filter(rollups.day_q(parts), paid__gt=0), f)
                .values('ship_country', 'ship_region').annotate(revenue=Sum('revenue'), orders=Sum('paid'))
                .order_by())
        for r in rows:
            totals[(r['ship_country'], r['ship_region'])] = [r['revenue'], r['orders']]
    if parts.raw:
        rows = (_country(Order.objects.filter(status__in=PAID_STATUSES).filter(rollups.raw_q(parts, 'created_at')), f)
                .values('ship_country', 'ship_region')
                .annotate(revenue=Sum(F('subtotal') + F('shipping_cost')), orders=Count('pk'))
                .order_by())
        for r in rows:
            t = totals.setdefault((r['ship_country'], r['ship_region']), [0, 0])
            t[0] += r['revenue']
            t[1] += r['orders']
    rows = [{'ship_country': c, 'ship_region': reg, 'revenue': rev, 'orders': n}
            for (c, reg), (rev, n) in totals.items()]
    return sorted(rows, key=lambda r: (-r['revenue'], r['ship_country'], r['ship_region']))


def paid_order_counts(f):
    """{'cur': n, 'cmp': n}: paid orders in the current and comparison windows."""
    covered = rollups.coverage(f)
    named = [(name, rollups.split(w.start, w.end, covered))
             for name, w in (('cur', f.current), ('cmp', f.comparison)) if w is not None]
    result = {name: 0 for name, _ in named}
    aggs = {name: Sum('paid', filter=rollups.day_q(p)) for name, p in named if p.has_days}
    if aggs:
        rolled = Q()
        for _, p in named:
            if p.has_days:
                rolled |= rollups.day_q(p)
        for name, value in _country(DailyOrderRollup.objects.filter(rolled), f).aggregate(**aggs).items():
            result[name] += value or 0
    aggs = {name: Count('pk', filter=rollups.raw_q(p, 'created_at')) for name, p in named if p.raw}
    if aggs:
        raw = Q()
        for _, p in named:
            raw |= rollups.raw_q(p, 'created_at')
        for name, value in (_country(Order.objects.filter(status__in=PAID_STATUSES).filter(raw), f)
                            .aggregate(**aggs).items()):
            result[name] += value
    return result
