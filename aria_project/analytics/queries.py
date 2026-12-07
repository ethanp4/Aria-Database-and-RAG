"""Bounded, index-backed aggregate queries shared by the analytics tabs.

Each function is ONE query. Windows are ranges on indexed timestamp columns
(orders.created_at, refunds.created_at/decided_at/refunded_at, orders.shipped_at); groupings
return at most one row per day, product, region, status or carrier, never per order.
"""
from datetime import timedelta

from django.db.models import Count, F, Min, OuterRef, Q, Subquery, Sum, Window
from django.db.models.functions import TruncDate

from orders.models import Order, OrderItem
from products.models import Product
from refunds.models import DuplicateRefundFlag, Refund

from .common import PAID_STATUSES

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


def orders_by_day(f, start, end):
    """{date: {...}} for every order created in [start, end): paid count, revenue (items +
    shipping charged, excl. tax), collected (incl. tax), declined / out-of-stock attempts."""
    paid = Q(status__in=PAID_STATUSES)
    qs = _country(Order.objects.filter(created_at__gte=start, created_at__lt=end), f)
    rows = (qs.annotate(day=TruncDate('created_at')).values('day')
            .annotate(paid=Count('pk', filter=paid),
                      revenue=Sum(F('subtotal') + F('shipping_cost'), filter=paid),
                      collected=Sum('total_amount', filter=paid),
                      declined=Count('pk', filter=Q(status=Order.Status.PAYMENT_FAILED)),
                      oos=Count('pk', filter=Q(status=Order.Status.OUT_OF_STOCK)))
            .order_by())
    return {r['day']: r for r in rows}


def days_with_orders(f, windows):
    """[count of distinct days with a paid order in each window] (one query, at most one row per day)."""
    windows = [w for w in windows if w is not None]
    if not windows:
        return []
    qs = _country(Order.objects.filter(status__in=PAID_STATUSES).filter(_either(windows, 'created_at')), f)
    days = set(qs.annotate(day=TruncDate('created_at')).values_list('day', flat=True).distinct().order_by())
    return [sum(1 for d in days if w.first_day <= d <= w.last_day) for w in windows]


def items_by_product(f, windows=None):
    """Per product: units / revenue / cost of goods in the current and comparison windows
    (paid orders only). At most one row per product in the catalogue."""
    cur, cmp = f.current, f.comparison
    windows = windows or (cur, cmp)
    qs = _country(OrderItem.objects.filter(order__status__in=PAID_STATUSES)
                  .filter(_either(windows, 'order__created_at')), f, 'order__')
    cost = F('quantity') * F('product__cost')
    aggs = {}
    for name, w in (('cur', cur), ('cmp', cmp)):
        if w is None:
            continue
        q = w.q('order__created_at')
        aggs[f'units_{name}'] = Sum('quantity', filter=q)
        aggs[f'rev_{name}'] = Sum('line_total', filter=q)
        aggs[f'cost_{name}'] = Sum(cost, filter=q)
    return list(qs.values('product_id', 'product__name', 'product__sku', 'product__category_id',
                          'product__category__name', 'product__cost', 'product__unit_price',
                          'product__stock_quantity', 'product__reorder_level', 'product__is_active')
                .annotate(**aggs).order_by())


def velocity(f, since, until):
    """{product_id: {name, units_28, units_cur}}: units sold since `since` (sales velocity) and
    in the current window, paid orders only, one row per product sold."""
    cur = f.current
    start = min(since, cur.start)
    qs = _country(OrderItem.objects.filter(order__status__in=PAID_STATUSES,
                                           order__created_at__gte=start,
                                           order__created_at__lt=until), f, 'order__')
    rows = (qs.values('product_id', 'product__name')
            .annotate(units_28=Sum('quantity', filter=Q(order__created_at__gte=since)),
                      units_cur=Sum('quantity', filter=cur.q('order__created_at')))
            .order_by())
    return {r['product_id']: {'id': r['product_id'], 'name': r['product__name'],
                              'units_28': r['units_28'] or 0, 'units_cur': r['units_cur'] or 0}
            for r in rows}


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
    the window) and repeat (2+ orders). One query (grouped subquery, aggregated outside)."""
    cur = f.current
    per = (_country(Order.objects.filter(status__in=PAID_STATUSES, account__isnull=False)
                    .filter(cur.q('created_at')), f)
           .values('account').annotate(n=Count('pk'), joined=Min('account__created_at')).order_by())
    return per.aggregate(
        active=Count('account'),
        repeat=Count('account', filter=Q(n__gte=2)),
        new=Count('account', filter=Q(joined__gte=cur.start)),
    )


def refund_money_and_open(f, now):
    """Refunded money excl. tax (current/comparison, by refunded_at) and open-queue counts."""
    cur, cmp = f.current, f.comparison
    money = Q(status=Refund.Status.REFUNDED) & _either((cur, cmp), 'refunded_at')
    code = f.country_code
    country = Q(order__ship_country=code) if code else Q()
    value = F('items__amount') - F('items__tax_amount')
    aggs = {
        'refunded_cur': Sum(value, filter=Q(status=Refund.Status.REFUNDED) & cur.q('refunded_at') & country),
        'open': Count('pk', distinct=True, filter=Q(status=Refund.Status.REQUESTED)),
        'open_high_late': Count('pk', distinct=True, filter=Q(
            status=Refund.Status.REQUESTED, risk_level=Refund.RiskLevel.HIGH,
            created_at__lt=now - timedelta(hours=24))),
        'oldest_high': Min('created_at', filter=Q(status=Refund.Status.REQUESTED,
                                                  risk_level=Refund.RiskLevel.HIGH)),
    }
    if cmp is not None:
        aggs['refunded_cmp'] = Sum(value, filter=Q(status=Refund.Status.REFUNDED)
                                   & cmp.q('refunded_at') & country)
    return Refund.objects.filter(money | Q(status=Refund.Status.REQUESTED)).aggregate(**aggs)


def open_flags():
    return DuplicateRefundFlag.objects.filter(reviewed=False).aggregate(
        n=Count('pk'), amount=Sum('matched_refund__amount'))


def regions(f):
    cur = f.current
    return list(_country(Order.objects.filter(status__in=PAID_STATUSES).filter(cur.q('created_at')), f)
                .values('ship_country', 'ship_region')
                .annotate(revenue=Sum(F('subtotal') + F('shipping_cost')), orders=Count('pk'))
                .order_by('-revenue'))


def paid_order_counts(f):
    cur, cmp = f.current, f.comparison
    qs = _country(Order.objects.filter(status__in=PAID_STATUSES)
                  .filter(_either((cur, cmp), 'created_at')), f)
    aggs = {'cur': Count('pk', filter=cur.q('created_at'))}
    if cmp is not None:
        aggs['cmp'] = Count('pk', filter=cmp.q('created_at'))
    return qs.aggregate(**aggs)
