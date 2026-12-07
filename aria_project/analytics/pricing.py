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
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum
from django.utils import timezone

from orders.models import OrderItem
from products.models import Product, Promotion

from . import queries as q
from . import rollups
from .models import DailyProductRollup
from .common import PAID_STATUSES, ZERO, Column, Table, dec, pct

PROMO_ROWS = 12
PROMO_MAX_DAYS = 366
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


def _promo_window(promo, now):
    """[start, end) a promotion's results cover: while it ran, up to now, at most the last
    PROMO_MAX_DAYS days (a year-long sale doesn't make the tab scan a year of raw orders)."""
    end = min(promo['ends_at'], now)
    return max(promo['starts_at'], end - timedelta(days=PROMO_MAX_DAYS)), end


def _promo_products(promos):
    """{promotion_id: {product ids}}: the listed products plus the promotion's category (1 query)."""
    ids = [p['promotion_id'] for p in promos]
    categories = {p['category_id'] for p in promos if p['category_id']}
    listed, by_category = {}, {}
    for product_id, category_id, promotion_id in (
            Product.objects.filter(Q(promotions__promotion_id__in=ids) | Q(category_id__in=categories))
            .values_list('product_id', 'category_id', 'promotions__promotion_id')):
        listed.setdefault(promotion_id, set()).add(product_id)
        by_category.setdefault(category_id, set()).add(product_id)
    return {p['promotion_id']: listed.get(p['promotion_id'], set())
            | (by_category.get(p['category_id'], set()) if p['category_id'] else set()) for p in promos}


def _promo_results(promos, now, f):
    """{promotion_id: (units, revenue, cost)} of the promoted products' paid sales while each
    promotion ran (live or ended ones only). Whole covered days come from the daily product
    rollup, the partial first/last day and uncovered days from the order lines (analytics/rollups.py):
    at most 3 queries for all the listed promotions."""
    ran = [p for p in promos if promotion_status(p, now)[0] in ('live', 'ended')]
    if not ran:
        return {}
    products = _promo_products(ran)                                                               # 1
    covered = rollups.coverage(f)
    rolled, raw = {}, {}
    rolled_q, raw_q = Q(), Q()
    for p in ran:
        pid, ids = p['promotion_id'], products[p['promotion_id']]
        start, end = _promo_window(p, now)
        if not ids or start >= end:
            continue
        parts = rollups.split(start, end, covered)
        if parts.has_days:
            cond = rollups.day_q(parts) & Q(product_id__in=ids)
            rolled_q |= cond
            rolled.update({f'u{pid}': Sum('units', filter=cond), f'r{pid}': Sum('revenue', filter=cond),
                           f'c{pid}': Sum(F('units') * F('product__cost'), filter=cond)})
        if parts.raw:
            cond = rollups.raw_q(parts, 'order__created_at') & Q(product_id__in=ids)
            raw_q |= cond
            raw.update({f'u{pid}': Sum('quantity', filter=cond), f'r{pid}': Sum('line_total', filter=cond),
                        f'c{pid}': Sum(F('quantity') * F('product__cost'), filter=cond)})
    sums = {}
    if rolled:
        for key, value in q._country(DailyProductRollup.objects.filter(rolled_q), f).aggregate(**rolled).items():  # 2
            q._add(sums, key, value)
    if raw:
        qs = q._country(OrderItem.objects.filter(order__status__in=PAID_STATUSES).filter(raw_q), f, 'order__')
        for key, value in qs.aggregate(**raw).items():                                           # 3
            q._add(sums, key, value)
    return {p['promotion_id']: (sums.get(f"u{p['promotion_id']}") or 0, dec(sums.get(f"r{p['promotion_id']}")),
                                dec(sums.get(f"c{p['promotion_id']}"))) for p in ran}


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
                          'category_id', 'category__name', 'n_products')[:PROMO_ROWS])          # 1
    results = _promo_results(promos, now, f)                                                     # 2-4
    margin = ExpressionWrapper((F('unit_price') - F('cost')) * 100 / F('unit_price'),
                               output_field=DecimalField(max_digits=12, decimal_places=4))
    price_rows = list(Product.objects.filter(is_active=True, cost__gt=0, unit_price__gt=0)
                      .annotate(margin=margin).order_by('margin', 'name', 'pk')
                      .values('product_id', 'name', 'sku', 'cost', 'unit_price', 'stock_quantity',
                              'margin')[:PRICE_ROWS])                                           # 5
    ids = [r['product_id'] for r in price_rows]
    sold = {r['product_id']: r['units'] for r in
            OrderItem.objects.filter(product_id__in=ids, order__status__in=PAID_STATUSES,
                                     order__created_at__gte=since)
            .values('product_id').annotate(units=Sum('quantity')).order_by()}                   # 6
    blended = q.sales_and_cost(f)                                                                # 7
    target, floor = settings.ANALYTICS_TARGET_MARGIN_PCT, settings.ANALYTICS_MARGIN_FLOOR_PCT
    counts = Product.objects.filter(is_active=True).annotate(margin=margin).aggregate(
        below_target=Count('pk', filter=Q(cost__gt=0, unit_price__gt=0, margin__lt=target)),
        below_floor=Count('pk', filter=Q(cost__gt=0, unit_price__gt=0, margin__lt=floor)),
        no_cost=Count('pk', filter=Q(cost=0)))                                                  # 8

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
        ran = status in ('live', 'ended')
        if ran:
            promo_revenue += revenue
        rows.append({**p, 'status': status, 'status_label': label, 'end_text': _end_text(p, status),
                     'promotion_id_str': str(p['promotion_id']),
                     'scope': p['category__name'] or f"{p['n_products']} product{'s' if p['n_products'] != 1 else ''}",
                     # results only for promotions that ran: a scheduled or switched-off one never
                     # discounted anything, so the products' sales in its dates aren't its results
                     'units': units if ran else None,
                     'revenue': revenue if ran else None,
                     'margin': pct(revenue - cost, revenue) if ran and revenue else None})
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
