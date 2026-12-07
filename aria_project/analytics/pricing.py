"""Admin "Pricing & promotions" tab (Figma 2209:843): promotion results, margin by product
with a rule-based suggestion, and the figures behind Create sale (2210:898) and Set price
(2215:1003). Read-only; the writes live in products/services.py.

Promotion results count the promoted products' paid sales during the promotion window
(the order lines store the price paid, not which promotion applied). Bundles / "bought
together" analysis is not built: it is recommendation-style analytics (out of scope).
"""
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import connection
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum
from django.utils import timezone

from orders.models import OrderItem
from products.models import Product, Promotion

from . import queries as q
from .common import PAID_STATUSES, ZERO, Column, Table, dec, pct

PROMO_ROWS = 12
PRICE_ROWS = 12
VELOCITY_DAYS = 28


def promotion_status(promo, now):
    if not promo['is_active']:
        return 'off', 'Switched off'
    if promo['starts_at'] > now:
        return 'scheduled', 'Scheduled'
    if promo['ends_at'] <= now:
        return 'ended', 'Ended'
    return 'live', 'Live'


def _promo_results(ids, now, country):
    """{promotion_id: (units, revenue, cost)}: one grouped query over the listed promotions."""
    if not ids:
        return {}
    through = Promotion.products.through._meta.db_table
    sql = f"""
        SELECT pr.promotion_id, COALESCE(SUM(oi.quantity), 0), COALESCE(SUM(oi.line_total), 0),
               COALESCE(SUM(oi.quantity * p.cost), 0)
        FROM promotions pr
        JOIN orders o ON o.created_at >= pr.starts_at AND o.created_at < LEAST(pr.ends_at, %s)
                     AND o.status = ANY(%s) {'AND o.ship_country = %s' if country else ''}
        JOIN order_items oi ON oi.order_id = o.order_id
        JOIN products p ON p.product_id = oi.product_id
        WHERE pr.promotion_id = ANY(%s)
          AND (p.category_id = pr.category_id
               OR EXISTS (SELECT 1 FROM {through} pp
                          WHERE pp.promotion_id = pr.promotion_id AND pp.product_id = p.product_id))
        GROUP BY pr.promotion_id
    """
    params = [now, list(PAID_STATUSES)] + ([country] if country else []) + [list(ids)]
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return {row[0]: (row[1], Decimal(row[2]), Decimal(row[3])) for row in cursor.fetchall()}


def _end_text(promo, status):
    """What the End sale / Switch off confirmation says (live and scheduled promotions only)."""
    if status == 'live':
        return (f'Shoppers stop getting {promo["percent_off"]}% off right away and see the regular price. '
                'Its results so far stay on this tab as Ended. To run it again, create a new sale.')
    if status == 'scheduled':
        start = timezone.localtime(promo['starts_at'])
        return (f'It will not start on {start:%b} {start.day}. It is switched off for good; '
                'to run it later, create a new sale.')
    return ''


def margin_pct(price, cost):
    if not price or not cost:
        return None
    return round(float((Decimal(price) - Decimal(cost)) / Decimal(price) * 100), 1)


def suggestion(margin, sold_28, stock):
    target, floor = settings.ANALYTICS_TARGET_MARGIN_PCT, settings.ANALYTICS_MARGIN_FLOOR_PCT
    if margin is None:
        return 'neutral', 'Cost not set'
    if margin < floor:
        return 'error', f'Below {floor}% floor'
    if margin < target:
        return 'warning', 'Raise price'
    if not sold_28 and stock > 0:
        return 'info', 'Put on sale'
    return 'neutral', 'Hold'


def pricing(f):
    now = f.now
    cur = f.current
    since = now - timedelta(days=VELOCITY_DAYS)
    promos = list(Promotion.objects.filter(ends_at__gt=cur.start)
                  .annotate(n_products=Count('products'))
                  .order_by('-starts_at', '-promotion_id')
                  .values('promotion_id', 'name', 'percent_off', 'starts_at', 'ends_at', 'is_active',
                          'category__name', 'n_products')[:PROMO_ROWS])                         # 1
    results = _promo_results([p['promotion_id'] for p in promos], now, f.country_code)          # 2
    margin = ExpressionWrapper((F('unit_price') - F('cost')) * 100 / F('unit_price'),
                               output_field=DecimalField(max_digits=12, decimal_places=4))
    price_rows = list(Product.objects.filter(is_active=True, cost__gt=0, unit_price__gt=0)
                      .annotate(margin=margin).order_by('margin', 'name', 'pk')
                      .values('product_id', 'name', 'sku', 'cost', 'unit_price', 'stock_quantity',
                              'margin')[:PRICE_ROWS])                                           # 3
    ids = [r['product_id'] for r in price_rows]
    sold = {r['product_id']: r['units'] for r in
            OrderItem.objects.filter(product_id__in=ids, order__status__in=PAID_STATUSES,
                                     order__created_at__gte=since)
            .values('product_id').annotate(units=Sum('quantity')).order_by()}                   # 4
    blended = q.sales_and_cost(f)                                                                # 5
    target, floor = settings.ANALYTICS_TARGET_MARGIN_PCT, settings.ANALYTICS_MARGIN_FLOOR_PCT
    counts = Product.objects.filter(is_active=True).annotate(margin=margin).aggregate(
        below_target=Count('pk', filter=Q(cost__gt=0, unit_price__gt=0, margin__lt=target)),
        below_floor=Count('pk', filter=Q(cost__gt=0, unit_price__gt=0, margin__lt=floor)),
        no_cost=Count('pk', filter=Q(cost=0)))                                                  # 6

    rows = []
    live = scheduled = 0
    promo_revenue = ZERO
    live_discounts = []
    for p in promos:
        status, label = promotion_status(p, now)
        units, revenue, cost = results.get(p['promotion_id'], (0, ZERO, ZERO))
        if status == 'live':
            live += 1
            live_discounts.append(p['percent_off'])
        elif status == 'scheduled':
            scheduled += 1
        if status in ('live', 'ended'):
            promo_revenue += revenue
        rows.append({**p, 'status': status, 'status_label': label, 'end_text': _end_text(p, status),
                     'promotion_id_str': str(p['promotion_id']),
                     'scope': p['category__name'] or f"{p['n_products']} product{'s' if p['n_products'] != 1 else ''}",
                     'units': units if status != 'scheduled' else None,
                     'revenue': revenue if status != 'scheduled' else None,
                     'margin': pct(revenue - cost, revenue) if revenue else None})
    prices = []
    for r in price_rows:
        m = margin_pct(r['unit_price'], r['cost'])
        tone, label = suggestion(m, sold.get(r['product_id'], 0), r['stock_quantity'])
        prices.append({**r, 'margin': m, 'per_week': round((sold.get(r['product_id']) or 0) / 4, 1),
                       'tone': tone, 'suggestion': label})
    blended_margin = pct(dec(blended['rev']) - dec(blended['cost']), blended['rev'])
    kpis = [
        {'label': 'Live promotions', 'value': live, 'kind': 'int', 'note': f'{scheduled} scheduled'},
        {'label': 'Promotion revenue', 'value': promo_revenue, 'kind': 'money',
         'note': 'promoted products, during the sale'},
        {'label': 'Avg discount live', 'value': round(sum(live_discounts) / len(live_discounts), 1)
         if live_discounts else None, 'kind': 'pct', 'note': 'percent off'},
        {'label': 'Blended margin', 'value': blended_margin, 'kind': 'pct', 'note': 'paid sales this period'},
        {'label': 'Below target margin', 'value': counts['below_target'], 'kind': 'int',
         'note': f'under {target}% · {counts["below_floor"]} under the {floor}% floor'},
    ]
    tables = [
        Table('promotions', 'Sales and promotions', [
            Column('Promotion'), Column('Applies to'), Column('Discount %', 'pct'), Column('Starts', 'date'),
            Column('Ends', 'date'), Column('Status'), Column('Units', 'int'), Column('Revenue', 'money'),
            Column('Margin %', 'pct')],
              [[r['name'], r['scope'], r['percent_off'], r['starts_at'], r['ends_at'], r['status_label'],
                r['units'], r['revenue'], r['margin']] for r in rows]),
        Table('prices', 'Lowest-margin products', [
            Column('Product'), Column('SKU'), Column('Cost', 'money'), Column('Price', 'money'),
            Column('Margin %', 'pct'), Column('Sold / week', 'int'), Column('Suggestion')],
              [[r['name'], r['sku'], r['cost'], r['unit_price'], r['margin'], r['per_week'], r['suggestion']]
               for r in prices]),
    ]
    return {'kpis': kpis, 'promotions': rows, 'prices': prices, 'counts': counts, 'tables': tables,
            'target': target, 'floor': floor, 'blended_margin': blended_margin}


# --- Set price / Create sale helpers --------------------------------------------------------

def product_facts(product, now=None):
    """Cost, price, margin and recent sales for the Set price page (2 small queries)."""
    now = now or timezone.now()
    sold = (OrderItem.objects.filter(product=product, order__status__in=PAID_STATUSES,
                                     order__created_at__gte=now - timedelta(days=VELOCITY_DAYS))
            .aggregate(n=Sum('quantity'))['n'] or 0)
    return {
        'cost': product.cost, 'price': product.unit_price,
        'margin': margin_pct(product.unit_price, product.cost),
        'per_week': round(sold / 4, 1), 'on_hand': product.stock_quantity,
        'floor': settings.ANALYTICS_MARGIN_FLOOR_PCT, 'target': settings.ANALYTICS_TARGET_MARGIN_PCT,
    }


def sale_preview(products, percent):
    """Sale price and margin per product at `percent` off; flags rows under the margin floor."""
    floor = settings.ANALYTICS_MARGIN_FLOOR_PCT
    rows = []
    for p in products:
        sale = (p.unit_price * (100 - percent) / 100).quantize(Decimal('0.01'))
        m = margin_pct(sale, p.cost) if sale else None
        rows.append({'product': p, 'sale_price': sale, 'margin': m,
                     'below_floor': m is not None and m < floor})
    return rows
