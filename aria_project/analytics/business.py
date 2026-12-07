"""Admin analytics tabs (Figma Data Screen 2178:344 Overview, 2179:403 Sales, 2180:441 Refunds
& risk, 2181:493 Products & inventory, 2182:548 Operations).

Each builder runs a handful of bounded aggregates (see analytics/queries.py; the count per
tab is pinned by assertNumQueries in analytics/tests) and returns plain data: figures for
the template, chart specs for static/js/charts.js and the tables used by the accessible
data page and the CSV export. Results are cached by the view (analytics/views.py).

Money is CAD: every product and order in the store is priced in CAD (the legacy currency
column is CAD on every row), so nothing is converted. Estimates (fulfilment, payment fees,
overhead, marketing) come from settings.ANALYTICS_ESTIMATES and are labelled as estimates.
"""
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Count, Min, Q, Sum, Window
from django.db.models.functions import TruncDate
from django.urls import reverse

from accounts.regions import REGIONS
from orders.models import Order
from refunds.models import DuplicateRefundFlag, Refund

from . import queries as q, rollups
from .common import (ZERO, Column, Median, Table, bucket_weeks, chart, dec, delta, elapsed,
                     estimates, hours, pct)

TOP_PRODUCTS = 5
SALES_TOP = 8
VELOCITY_DAYS = 28
REGION_ROWS = 4
LOW_STOCK_CAP = 60


def _sum_days(by_day, key):
    """Total of `key` over one window's days (orders_by_day gives each window its own days)."""
    if by_day is None:
        return None
    return sum((row.get(key) or 0 for row in by_day.values()), 0)


def _money_rows(items, suffix):
    return (sum((dec(r.get(f'rev_{suffix}')) for r in items), ZERO),
            sum((dec(r.get(f'cost_{suffix}')) for r in items), ZERO))


def _pnl(revenue, orders, collected, cogs, refunds):
    est = estimates()
    revenue, collected, cogs, refunds = dec(revenue), dec(collected), dec(cogs), dec(refunds)
    fulfilment = est['fulfilment_per_order'] * orders
    fees = collected * est['payment_fee_pct'] / 100 + est['payment_fee_fixed'] * orders
    overhead = revenue * est['overhead_pct'] / 100
    marketing = revenue * est['marketing_pct'] / 100
    gross = revenue - cogs
    net = gross - refunds - fulfilment - fees - overhead - marketing
    return {
        'revenue': revenue, 'cogs': cogs, 'gross': gross, 'refunds': refunds,
        'fulfilment': fulfilment, 'fees': fees, 'overhead': overhead, 'marketing': marketing,
        'net': net, 'orders': orders, 'aov': (revenue / orders) if orders else None,
        'gross_margin': pct(gross, revenue), 'net_margin': pct(net, revenue),
    }


def _kpi(label, value, kind, change=None, note='', fmt='money'):
    return {'label': label, 'value': value, 'kind': kind, 'delta': change, 'note': note, 'fmt': fmt}


def _month_key(day):
    return (day.year, day.month)


def _months(window):
    out = []
    y, m = window.first_day.year, window.first_day.month
    while (y, m) <= _month_key(window.last_day):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _month_label(key, multi_year):
    from datetime import date
    d = date(key[0], key[1], 1)
    return f'{d:%b} {d:%y}' if multi_year else f'{d:%b}'


def _stock_status(stock, reorder):
    if stock <= 0:
        return 'out', 'Out of stock'
    if stock <= reorder:
        return 'low', f'Low · {stock} left'
    return 'ok', 'In stock'


# --- Comparison coverage ---------------------------------------------------------------------

# a comparison window needs paid orders on at least this share of the number of days the
# current window has them; below that a % change says more about missing data than the business
MIN_COMPARISON_COVERAGE = 0.5


def apply_comparison_coverage(f):
    """Mark the filters' comparison as missing when its window has too little data (1 query).

    The seeded store's data starts about 12 months back, so "same dates last year" on a
    year-to-date view covers a few December days and showed +27,914 %.
    """
    f.comparison_missing = False
    cmp = f.requested_comparison
    if cmp is None:
        return f
    cur_days, cmp_days = q.days_with_orders(f, [f.current, cmp])
    f.comparison_missing = cmp_days == 0 or cmp_days < cur_days * MIN_COMPARISON_COVERAGE
    return f


# --- Overview ------------------------------------------------------------------------------

def overview(f):
    now = f.now
    cur, cmp, ly = f.current, f.comparison, f.last_year
    by_day, by_cmp, by_ly = q.orders_by_day(f, [cur, cmp, ly])  # 1
    items = q.items_by_product(f)                               # 2
    refunds = q.refund_money_and_open(f, now)                   # 3
    stock = q.stock_summary(cur.start)                          # 4
    slow = q.slow_movers(now, 4)                                # 5
    buyers = q.customers(f)                                     # 6
    flags = q.open_flags()                                      # 7
    holds = q.unreleased_holds()                                # 8

    rev_c, cogs_c = _money_rows(items, 'cur')
    p = _pnl(_sum_days(by_day, 'revenue'), _sum_days(by_day, 'paid'),
             _sum_days(by_day, 'collected'), cogs_c, refunds['refunded_cur'])
    pc = None
    if cmp is not None:
        _, cogs_p = _money_rows(items, 'cmp')
        pc = _pnl(_sum_days(by_cmp, 'revenue'), _sum_days(by_cmp, 'paid'),
                  _sum_days(by_cmp, 'collected'), cogs_p, refunds.get('refunded_cmp'))
    cmp_of = (lambda k: pc[k]) if pc else (lambda k: None)
    kpis = [
        _kpi('Net revenue', p['revenue'], 'money', delta(p['revenue'], cmp_of('revenue'))),
        _kpi('Gross profit', p['gross'], 'money', delta(p['gross'], cmp_of('gross')),
             note=f"{p['gross_margin'] or 0}% margin"),
        _kpi('Net profit (estimate)', p['net'], 'money', delta(p['net'], cmp_of('net')),
             note=f"{p['net_margin'] or 0}% margin"),
        _kpi('Orders', p['orders'], 'int', delta(p['orders'], cmp_of('orders'))),
        _kpi('Avg order value', p['aov'], 'money', delta(p['aov'], cmp_of('aov'))),
    ]

    # revenue by month: this period vs the same months last year (always year over year)
    months = _months(cur)
    this_year = {m: Decimal(0) for m in months}
    last_year = {m: Decimal(0) for m in months}
    for day, row in by_day.items():
        this_year[_month_key(day)] += dec(row['revenue'])
    for day, row in by_ly.items():
        key = (day.year + 1, day.month)
        if key in last_year:
            last_year[key] += dec(row['revenue'])
    multi_year = len({m[0] for m in months}) > 1
    labels = [_month_label(m, multi_year) for m in months]
    best = max(months, key=lambda m: this_year[m]) if any(this_year.values()) else None
    # a month with no revenue last year has nothing to compare with (the data may not go back
    # that far): it shows "—" and isn't counted as "ahead"
    for m in months:
        if not last_year[m]:
            last_year[m] = None
    compared = [m for m in months if last_year[m] is not None]
    ahead = sum(1 for m in compared if this_year[m] > last_year[m])
    monthly = [{'label': labels[i], 'this_year': this_year[m], 'last_year': last_year[m]}
               for i, m in enumerate(months)]
    charts = {
        'monthly': chart(
            'column_line', labels,
            [{'name': f'{cur.last_day.year} revenue', 'values': [this_year[m] for m in months],
              'slot': 1, 'type': 'bar'},
             {'name': 'Same month last year', 'values': [last_year[m] for m in months],
              'slot': 2, 'type': 'line'}],
            fmt='money', summary=f'Net revenue by month, {len(months)} months, compared with last year where it had sales.',
            highlight=months.index(best) if best else None),
    }

    # where each dollar goes (estimates labelled)
    def line(label, amount, estimate=False, total=False):
        return {'label': label, 'amount': amount, 'pct': pct(abs(amount), p['revenue']),
                'estimate': estimate, 'total': total}
    pnl_rows = [
        line('Net revenue', p['revenue'], total=True),
        line('Cost of goods', -p['cogs']),
        line('Gross profit', p['gross'], total=True),
        line('Shipping & fulfilment', -p['fulfilment'], estimate=True),
        line('Staff & overhead', -p['overhead'], estimate=True),
        line('Marketing', -p['marketing'], estimate=True),
        line('Payment fees', -p['fees'], estimate=True),
        # items refunded, excl. tax (tax refunded is not revenue); the Refunds tab shows money incl. tax
        line('Refunds & returns (excl. tax)', -p['refunds']),
        line('Net profit (estimate)', p['net'], total=True),
    ]

    top = sorted((r for r in items if r.get('units_cur')), key=lambda r: (-r['units_cur'], r['product__name']))
    top_products = [{
        'name': r['product__name'], 'sku': r['product__sku'], 'units': r['units_cur'],
        'revenue': dec(r['rev_cur']), 'margin': pct(dec(r['rev_cur']) - dec(r['cost_cur']), r['rev_cur']),
        'change': delta(r['units_cur'], r.get('units_cmp') or 0) if cmp is not None else None,
    } for r in top[:TOP_PRODUCTS]]

    cats = {}
    for r in items:
        if not r.get('rev_cur'):
            continue
        key = r['product__category__name'] or 'Uncategorised'
        c = cats.setdefault(key, {'name': key, 'revenue': ZERO, 'cost': ZERO})
        c['revenue'] += dec(r['rev_cur'])
        c['cost'] += dec(r['cost_cur'])
    categories = sorted(cats.values(), key=lambda c: -(c['revenue'] - c['cost']))
    top_gp = max((c['revenue'] - c['cost'] for c in categories), default=0)
    for c in categories:
        c['profit'] = c['revenue'] - c['cost']
        c['margin'] = pct(c['profit'], c['revenue'])
        c['bar'] = max(round(float(c['profit']) / float(top_gp) * 100, 1), 0) if top_gp > 0 else 0

    active = buyers['active'] or 0
    who = {'active': active, 'new': buyers['new'] or 0, 'repeat': buyers['repeat'] or 0,
           'repeat_rate': pct(buyers['repeat'] or 0, active), 'new_share': pct(buyers['new'] or 0, active)}

    attention = _attention(flags, refunds, holds, stock, by_day, cur, now)

    tables = [
        Table('kpis', 'Headline figures', [Column('Measure'), Column('This period', 'money'),
                                           Column('Comparison', 'money'), Column('Change %', 'pct')],
              [[k['label'], k['value'], cmp_of(_KPI_KEYS[k['label']]),
                _signed(k['delta'])] for k in kpis]),
        Table('monthly', 'Net revenue by month vs last year',
              [Column('Month'), Column('This period', 'money'), Column('Same month last year', 'money')],
              [[m['label'], m['this_year'], m['last_year']] for m in monthly]),
        Table('pnl', 'Where each dollar goes', [Column('Line'), Column('Amount', 'money'),
                                                Column('% of revenue', 'pct'), Column('Estimate')],
              [[r['label'], r['amount'], r['pct'], 'Estimate' if r['estimate'] else ''] for r in pnl_rows],
              note=_ESTIMATE_NOTE),
        Table('top-products', 'Top products by units', [
            Column('Product'), Column('SKU'), Column('Units', 'int'), Column('Revenue', 'money'),
            Column('Margin %', 'pct'), Column('Units change %', 'pct')],
              [[r['name'], r['sku'], r['units'], r['revenue'], r['margin'], _signed(r['change'])]
               for r in top_products]),
        Table('categories', 'Categories by gross profit', [
            Column('Category'), Column('Revenue', 'money'), Column('Gross profit', 'money'),
            Column('Margin %', 'pct')],
              [[c['name'], c['revenue'], c['profit'], c['margin']] for c in categories]),
        Table('slow', f'Not selling (no sale in {q.SLOW_DAYS} days)', [
            Column('Product'), Column('SKU'), Column('On hand', 'int'), Column('Tied up at cost', 'money'),
            Column('Last sold', 'date')],
              [[r['name'], r['sku'], r['stock_quantity'], r['tied'], r['last_sold']] for r in slow['rows']],
              note=f"{slow['count']} products in total."),
        Table('customers', 'Who is buying', [Column('Measure'), Column('Value', 'int')],
              [['Active customers', who['active']], ['New accounts this period', who['new']],
               ['Customers with 2+ orders', who['repeat']]]),
    ]
    return {
        'kpis': kpis, 'pnl': pnl_rows, 'monthly': monthly, 'best_month': monthly[months.index(best)] if best else None,
        'ahead': ahead, 'month_count': len(compared), 'top_products': top_products,
        'categories': categories[:6], 'slow': slow, 'who': who, 'attention': attention,
        'stock': stock, 'charts': charts, 'tables': tables, 'net': p, 'compare': pc,
    }


_KPI_KEYS = {'Net revenue': 'revenue', 'Gross profit': 'gross', 'Net profit (estimate)': 'net',
             'Orders': 'orders', 'Avg order value': 'aov'}
_ESTIMATE_NOTE = ('Estimates use configured rates (settings.ANALYTICS_ESTIMATES), not an accounting '
                  'system. Cost of goods uses each product’s current cost.')


def _signed(d):
    if not d:
        return None
    return d['value'] if d['dir'] != 'down' else -d['value']


def _attention(flags, refunds, holds, stock, by_day, cur, now):
    items = []
    if flags['n']:
        items.append({'title': f"{flags['n']} possible duplicate refund{'s' if flags['n'] != 1 else ''}",
                      'detail': 'Payout held until an admin reviews it', 'tag': 'Duplicate',
                      'url': reverse('refunds:flags')})
    if refunds['payout_declined']:
        n = refunds['payout_declined']
        items.append({'title': f"{n} refund payout{'s' if n != 1 else ''} declined by the provider",
                      'detail': 'Money still owed to the customer · retry or record a refund outside Aria',
                      'tag': 'Payments', 'url': reverse('payments:followups')})
    if holds:
        items.append({'title': f"{holds} card authorization{'s' if holds != 1 else ''} not released",
                      'detail': 'The hold may still be on the card · check with the gateway',
                      'tag': 'Payments', 'url': reverse('payments:followups')})
    if refunds['open_high_late']:
        oldest = hours(now - refunds['oldest_high']) if refunds['oldest_high'] else None
        items.append({'title': f"{refunds['open_high_late']} high-risk refund{'s' if refunds['open_high_late'] != 1 else ''} open over 24 h",
                      'detail': f'Oldest waiting {oldest:.0f} h · decide within 48 h' if oldest else '',
                      'tag': 'High risk',
                      'url': reverse('refunds:staff_queue') + '?status=requested&risk=high&sort=oldest'})
    if stock['out']:
        items.append({'title': f"{stock['out']} product{'s' if stock['out'] != 1 else ''} out of stock",
                      'detail': 'Shoppers can’t buy these', 'tag': 'Stock',
                      'url': reverse('products:staff_list') + '?stock=out'})
    if stock['low']:
        items.append({'title': f"{stock['low']} product{'s' if stock['low'] != 1 else ''} below reorder point",
                      'detail': 'See the restock list', 'tag': 'Stock',
                      'url': reverse('analytics:products')})
    paid = _sum_days(by_day, 'paid')
    declined = _sum_days(by_day, 'declined')
    rate = pct(declined, paid + declined)
    if rate is not None and rate >= settings.ANALYTICS_DECLINE_ALERT_PCT:
        items.append({'title': f'Card declines at {rate}%',
                      'detail': f'Alert threshold {settings.ANALYTICS_DECLINE_ALERT_PCT}% of checkout attempts',
                      'tag': 'Payments', 'url': reverse('analytics:sales')})
    if stock['no_cost']:
        items.append({'title': f"{stock['no_cost']} product{'s' if stock['no_cost'] != 1 else ''} without a cost",
                      'detail': 'Counted at CAD 0 cost, so margins look higher', 'tag': 'Data',
                      'url': reverse('products:staff_list')})
    return items


# --- Sales ---------------------------------------------------------------------------------

def sales(f):
    cur, cmp = f.current, f.comparison
    by_day, by_cmp = q.orders_by_day(f, [cur, cmp])             # 1
    items = q.items_by_product(f)                               # 2
    region_rows = q.regions(f)                                  # 3
    buyers = q.customers(f)                                     # 4

    def totals(days):
        if days is None:
            return None
        paid = _sum_days(days, 'paid')
        declined = _sum_days(days, 'declined')
        oos = _sum_days(days, 'oos')
        revenue = dec(_sum_days(days, 'revenue'))
        return {'paid': paid, 'declined': declined, 'oos': oos, 'revenue': revenue,
                'attempts': paid + declined + oos, 'aov': revenue / paid if paid else None,
                'success': pct(paid, paid + declined + oos)}
    t, tc = totals(by_day), totals(by_cmp)
    g = (lambda k: tc[k]) if tc else (lambda k: None)
    returning = pct(buyers['repeat'] or 0, buyers['active'] or 0)
    kpis = [
        _kpi('Net revenue', t['revenue'], 'money', delta(t['revenue'], g('revenue'))),
        _kpi('Orders', t['paid'], 'int', delta(t['paid'], g('paid'))),
        _kpi('Average order value', t['aov'], 'money', delta(t['aov'], g('aov'))),
        _kpi('Payment success', t['success'], 'pct', delta(t['success'], g('success'), kind='pts'),
             note='of checkout attempts'),
        _kpi('Returning customers', returning, 'pct', None, note='2+ orders this period'),
    ]
    labels, values = bucket_weeks(cur, by_day, 'paid')
    peak = values.index(max(values)) if values and max(values) else None
    charts = {'weekly': chart('column', labels, [{'name': 'Paid orders', 'values': values, 'slot': 1,
                                                  'type': 'bar'}],
                              summary=f'Paid orders per week, {len(labels)} weeks.', highlight=peak)}
    funnel = [
        {'label': 'Paid', 'detail': 'Order confirmed and receipt sent', 'n': t['paid'],
         'pct': pct(t['paid'], t['attempts']), 'tone': 'success'},
        {'label': 'Card declined', 'detail': 'Customer told; no order confirmed', 'n': t['declined'],
         'pct': pct(t['declined'], t['attempts']), 'tone': 'error'},
        {'label': 'Out of stock at payment', 'detail': 'Charge voided; item sold out', 'n': t['oos'],
         'pct': pct(t['oos'], t['attempts']), 'tone': 'warning'},
    ]
    best = sorted((r for r in items if r.get('rev_cur')), key=lambda r: (-dec(r['rev_cur']), r['product__name']))
    top = []
    for r in best[:SALES_TOP]:
        status, status_label = _stock_status(r['product__stock_quantity'], r['product__reorder_level'])
        top.append({'id': r['product_id'], 'name': r['product__name'],
                    'category': r['product__category__name'] or 'Uncategorised',
                    'units': r['units_cur'], 'revenue': dec(r['rev_cur']),
                    'change': delta(dec(r['rev_cur']), dec(r.get('rev_cmp'))) if cmp is not None else None,
                    'stock': status, 'stock_label': status_label})
    countries = {}
    for code in ('CA', 'US'):
        rows = [r for r in region_rows if r['ship_country'] == code]
        total = sum((dec(r['revenue']) for r in rows), ZERO)
        shown = rows[:REGION_ROWS]
        rest = rows[REGION_ROWS:]
        lines = [{'name': REGIONS[code].get(r['ship_region'], r['ship_region']), 'revenue': dec(r['revenue']),
                  'orders': r['orders']} for r in shown]
        if rest:
            lines.append({'name': 'Other provinces' if code == 'CA' else 'Other states',
                          'revenue': sum((dec(r['revenue']) for r in rest), ZERO),
                          'orders': sum(r['orders'] for r in rest)})
        top_rev = max((ln['revenue'] for ln in lines), default=0)
        for ln in lines:
            ln['pct'] = pct(ln['revenue'], total)
            ln['bar'] = round(float(ln['revenue']) / float(top_rev) * 100, 1) if top_rev else 0
        countries[code] = {'name': 'Canada' if code == 'CA' else 'United States', 'total': total,
                           'lines': lines, 'shown': f.country in ('all', code)}
    tables = [
        Table('kpis', 'Headline figures', [Column('Measure'), Column('This period'), Column('Comparison')],
              [['Net revenue (CAD)', t['revenue'], g('revenue')], ['Orders', t['paid'], g('paid')],
               ['Average order value (CAD)', t['aov'], g('aov')], ['Payment success %', t['success'], g('success')],
               ['Returning customers %', returning, None]]),
        Table('weekly', 'Paid orders per week', [Column('Week starting'), Column('Orders', 'int')],
              list(map(list, zip(labels, values, strict=True)))),
        Table('funnel', 'Checkout attempts by outcome', [Column('Outcome'), Column('Attempts', 'int'),
                                                         Column('Share %', 'pct')],
              [[r['label'], r['n'], r['pct']] for r in funnel]),
        Table('top-products', 'Best-selling products by net revenue', [
            Column('Product'), Column('Category'), Column('Units', 'int'), Column('Net revenue', 'money'),
            Column('Change %', 'pct'), Column('Stock')],
              [[r['name'], r['category'], r['units'], r['revenue'], _signed(r['change']), r['stock_label']]
               for r in top]),
        Table('regions', 'Net revenue by province / state', [
            Column('Country'), Column('Province / state'), Column('Orders', 'int'), Column('Net revenue', 'money')],
              [[r['ship_country'], REGIONS.get(r['ship_country'], {}).get(r['ship_region'], r['ship_region']),
                r['orders'], dec(r['revenue'])] for r in region_rows]),
    ]
    return {'kpis': kpis, 'charts': charts, 'weekly': list(zip(labels, values, strict=True)), 'peak': peak,
            'funnel': funnel, 'attempts': t['attempts'], 'top': top, 'country_totals': countries,
            'tables': tables}


# --- Refunds & risk ------------------------------------------------------------------------

DECISION_BUCKETS = (('Under 4 h', 0, 4), ('4–12 h', 4, 12), ('12–24 h', 12, 24),
                    ('24–48 h', 24, 48), ('Over 48 h (promise missed)', 48, None))


def refunds(f):
    cur, cmp = f.current, f.comparison
    code = f.country_code
    base = Refund.objects.filter(order__ship_country=code) if code else Refund.objects.all()
    cur_q = cur.q('created_at')
    decided = Q(decided_at__isnull=False)
    aggs = {
        'n_cur': Count('pk', filter=cur_q),
        'median_cur': Median('wait', filter=cur_q & decided),
    }
    for s in Refund.Status.values:
        aggs[f's_{s}'] = Count('pk', filter=cur_q & Q(status=s))
    for r in Refund.RiskLevel.values:
        aggs[f'r_{r}'] = Count('pk', filter=cur_q & Q(risk_level=r))
        aggs[f'rd_{r}'] = Count('pk', filter=cur_q & Q(risk_level=r, status=Refund.Status.DECLINED))
    for i, (_, lo, hi) in enumerate(DECISION_BUCKETS):
        cond = cur_q & decided & Q(wait__gte=timedelta(hours=lo))
        if hi is not None:
            cond &= Q(wait__lt=timedelta(hours=hi))
        aggs[f'b{i}'] = Count('pk', filter=cond)
    if cmp is not None:
        aggs['n_cmp'] = Count('pk', filter=cmp.q('created_at'))
        aggs['median_cmp'] = Median('wait', filter=cmp.q('created_at') & decided)
    windows = cur_q | (cmp.q('created_at') if cmp else Q())
    agg = base.filter(windows).annotate(wait=elapsed('decided_at', 'created_at')).aggregate(**aggs)  # 1

    per_day = {r['day']: r for r in base.filter(cur_q).annotate(day=TruncDate('created_at'))
               .values('day').annotate(n=Count('pk')).order_by()}                                   # 2
    money_aggs = {'cur': Sum('amount', filter=cur.q('refunded_at')), 'n': Count('pk', filter=cur.q('refunded_at'))}
    if cmp is not None:
        money_aggs['cmp'] = Sum('amount', filter=cmp.q('refunded_at'))
    reason_rows = list(base.filter(status=Refund.Status.REFUNDED)
                       .filter(cur.q('refunded_at') | (cmp.q('refunded_at') if cmp else Q()))
                       .values('reason').annotate(**money_aggs).order_by())                         # 3
    orders = q.paid_order_counts(f)                                                                 # 4
    flag_rows = list(DuplicateRefundFlag.objects.filter(reviewed=False)
                     .select_related('order', 'account__profile', 'matched_refund')
                     .annotate(total=Window(Count('pk')))
                     .order_by('-created_at', '-flag_id')[:5])                                      # 5

    refunded_cur = sum((dec(r['cur']) for r in reason_rows), ZERO)
    refunded_cmp = sum((dec(r.get('cmp')) for r in reason_rows), ZERO) if cmp else None
    rate = pct(agg['n_cur'], orders['cur'], 2)
    rate_cmp = pct(agg.get('n_cmp'), orders.get('cmp'), 2) if cmp else None
    flags_total = flag_rows[0].total if flag_rows else 0
    kpis = [
        _kpi('Refunds requested', agg['n_cur'], 'int', delta(agg['n_cur'], agg.get('n_cmp'), good='down')),
        _kpi('Amount refunded', refunded_cur, 'money', delta(refunded_cur, refunded_cmp, good='down'),
             note='incl. tax'),
        _kpi('Refund rate', rate, 'pct', delta(rate, rate_cmp, kind='pts', good='down'), note='of paid orders'),
        _kpi('Median time to decide', hours(agg['median_cur']), 'hours',
             delta(hours(agg['median_cur']), hours(agg.get('median_cmp')), kind='abs', good='down'),
             note=f'{settings.ANALYTICS_REFUND_PROMISE_HOURS} h promise'),
        _kpi('Possible duplicates', flags_total, 'int', None, note='awaiting admin review'),
    ]
    labels = dict(Refund.Reason.choices)
    reasons = sorted(({'label': labels.get(r['reason'], r['reason']), 'total': dec(r['cur']), 'count': r['n']}
                      for r in reason_rows if r['n']), key=lambda r: -r['total'])
    top = max((r['total'] for r in reasons), default=0)
    for r in reasons:
        r['bar'] = round(float(r['total']) / float(top) * 100, 1) if top else 0
    n = agg['n_cur']
    decisions = [
        {'label': 'Approved or refunded', 'n': agg['s_approved'] + agg['s_refunded'], 'tone': 'success'},
        {'label': 'Payout declined', 'n': agg['s_payout_declined'], 'tone': 'warning'},
        {'label': 'Declined', 'n': agg['s_declined'], 'tone': 'error'},
        {'label': 'Open', 'n': agg['s_requested'], 'tone': 'info'},
        {'label': 'Cancelled by customer', 'n': agg['s_cancelled'], 'tone': 'neutral'},
    ]
    for d in decisions:
        d['pct'] = pct(d['n'], n)
    risk = [{'label': lbl, 'level': v, 'n': agg[f'r_{v}'], 'pct': pct(agg[f'r_{v}'], n),
             'declined_pct': pct(agg[f'rd_{v}'], agg[f'r_{v}'])} for v, lbl in Refund.RiskLevel.choices]
    decided_n = sum(agg[f'b{i}'] for i in range(len(DECISION_BUCKETS)))
    buckets = [{'label': lbl, 'n': agg[f'b{i}'], 'pct': pct(agg[f'b{i}'], decided_n), 'late': lo >= 48}
               for i, (lbl, lo, _hi) in enumerate(DECISION_BUCKETS)]
    w_labels, w_values = bucket_weeks(cur, per_day, 'n')
    charts = {'weekly': chart('column', w_labels, [{'name': 'Refunds requested', 'values': w_values,
                                                    'slot': 1, 'type': 'bar'}],
                              summary=f'Refund requests per week, {len(w_labels)} weeks.')}
    flags = [{'id': fl.pk, 'order': fl.order, 'matched': fl.matched_refund, 'created_at': fl.created_at,
              'customer': _flag_customer(fl), 'reason': fl.get_reason_display()} for fl in flag_rows]
    tables = [
        Table('reasons', 'Refunded money by reason', [Column('Reason'), Column('Refunds', 'int'),
                                                      Column('CAD refunded (incl. tax)', 'money')],
              [[r['label'], r['count'], r['total']] for r in reasons]),
        Table('decisions', 'How refunds requested this period were decided', [
            Column('Outcome'), Column('Refunds', 'int'), Column('Share %', 'pct')],
              [[d['label'], d['n'], d['pct']] for d in decisions]),
        Table('risk', 'Risk level at request', [Column('Risk'), Column('Refunds', 'int'),
                                                Column('Share %', 'pct'), Column('Declined %', 'pct')],
              [[r['label'], r['n'], r['pct'], r['declined_pct']] for r in risk]),
        Table('weekly', 'Refund requests per week', [Column('Week starting'), Column('Requests', 'int')],
              list(map(list, zip(w_labels, w_values, strict=True)))),
        Table('decision-time', 'Time from request to decision', [Column('Time'), Column('Refunds', 'int'),
                                                                Column('Share %', 'pct')],
              [[b['label'], b['n'], b['pct']] for b in buckets]),
        Table('flags', 'Possible duplicate refunds (newest 5)', [
            Column('Order'), Column('Customer'), Column('Matches'), Column('Why'), Column('Flagged', 'date')],
              [[fl['order'].reference, fl['customer'], fl['matched'].reference if fl['matched'] else '',
                fl['reason'], fl['created_at']] for fl in flags]),
    ]
    return {'kpis': kpis, 'reasons': reasons, 'decisions': decisions, 'risk': risk, 'buckets': buckets,
            'median': hours(agg['median_cur']), 'charts': charts, 'flags': flags, 'flags_total': flags_total,
            'requested': n, 'tables': tables, 'promise': settings.ANALYTICS_REFUND_PROMISE_HOURS}


def _flag_customer(flag):
    from refunds.console import customer_name
    return customer_name(flag)


# --- Products & inventory ------------------------------------------------------------------

def products(f):
    now = f.now
    cur = f.current
    since = now - timedelta(days=VELOCITY_DAYS)
    stock = q.stock_summary(cur.start)                                          # 1
    velocity = q.velocity(f, since, now)                                        # 2
    candidates = q.low_stock(LOW_STOCK_CAP)                                     # 3
    slow = q.slow_movers(now, 6)                                                # 4

    units_cur = sum(r['units_cur'] or 0 for r in velocity.values())
    sell_through = pct(units_cur, units_cur + (stock['on_hand'] or 0))
    kpis = [
        _kpi('Active products', stock['active'], 'int', None, note=f"{stock['new']} new this period"),
        _kpi('Out of stock', stock['out'], 'int', None, note='live'),
        _kpi('Below reorder point', stock['low'], 'int', None, note='live'),
        _kpi('Sell-through', sell_through, 'pct', None, note='units sold ÷ (sold + on hand)'),
        _kpi('Inventory value', dec(stock['value']), 'money', None, note='at cost'),
    ]
    restock = []
    for p in candidates:
        sold = (velocity.get(p['product_id']) or {}).get('units_28') or 0
        per_day = sold / VELOCITY_DAYS
        cover = round(p['stock_quantity'] / per_day, 1) if per_day else None
        status, label = _restock_status(p['stock_quantity'], cover)
        restock.append({**p, 'per_week': round(sold / 4, 1), 'cover': cover, 'status': status,
                        'status_label': label})
    restock.sort(key=lambda r: (r['cover'] is None, r['cover'] if r['cover'] is not None else 0,
                                r['stock_quantity'], r['name']))
    fastest = sorted((r for r in velocity.values() if r['units_28']), key=lambda r: (-r['units_28'], r['name']))[:5]
    top = fastest[0]['units_28'] if fastest else 0
    for r in fastest:
        r['bar'] = round(r['units_28'] / top * 100, 1) if top else 0
    tables = [
        Table('restock', 'What to restock first', [
            Column('Product'), Column('SKU'), Column('Category'), Column('On hand', 'int'),
            Column('Sold / week', 'int'), Column('Days of cover', 'days'), Column('Status')],
              [[r['name'], r['sku'], r['category__name'] or 'Uncategorised', r['stock_quantity'],
                r['per_week'], r['cover'], r['status_label']] for r in restock]),
        Table('fastest', f'Selling fastest (units, last {VELOCITY_DAYS} days)', [Column('Product'), Column('Units', 'int')],
              [[r['name'], r['units_28']] for r in fastest]),
        Table('slow', f'Sitting on the shelf (no sale in {q.SLOW_DAYS} days)', [
            Column('Product'), Column('SKU'), Column('On hand', 'int'), Column('Tied up at cost', 'money'),
            Column('Last sold', 'date')],
              [[r['name'], r['sku'], r['stock_quantity'], r['tied'], r['last_sold']] for r in slow['rows']],
              note=f"{slow['count']} products in total."),
    ]
    return {'kpis': kpis, 'restock': restock[:10], 'restock_total': len(restock), 'stock': stock,
            'fastest': fastest, 'slow': slow, 'tables': tables, 'velocity_days': VELOCITY_DAYS,
            'restock_capped': len(candidates) >= LOW_STOCK_CAP}


def _restock_status(stock, cover):
    if stock <= 0:
        return 'out', 'Out of stock'
    if cover is not None and cover <= 7:
        return 'reorder', 'Reorder now'
    return 'watch', 'Below reorder point'


# --- Operations ----------------------------------------------------------------------------

SHIP_BUCKETS = (('Under 24 h', 0, 24), ('24–48 h', 24, 48), ('2–5 days', 48, 120), ('Over 5 days', 120, None))
PIPELINE = (
    (Order.Status.PENDING_PAYMENT, 'Payment being confirmed'),
    (Order.Status.CONFIRMED, 'Paid, waiting to ship'),
    (Order.Status.SHIPPED, 'In transit to customer'),
    (Order.Status.DELIVERED, 'Delivered'),
)
EXITS = (Order.Status.PAYMENT_FAILED, Order.Status.OUT_OF_STOCK, Order.Status.CANCELLED,
         Order.Status.REFUNDED)


def _age_note(h):
    if h is None:
        return 'none waiting'
    return f'oldest {h:.0f} h' if h < 72 else f'oldest {h / 24:.0f} days'


def _median_hours(hist):
    m = rollups.hist_median(hist) if hist is not None else None
    return None if m is None else round(m, 1)


def operations(f):
    """Pipeline by status, shipping times, on-time share and carriers. Shipping times are whole-hour
    histograms (daily shipping rollup + raw rest): medians are interpolated within the hour and an
    order is late when it shipped ANALYTICS_SHIP_TARGET_HOURS or more after payment. Carrier
    deliveries and transit times count orders delivered in the period."""
    now = f.now
    cur, cmp = f.current, f.comparison
    target_h = settings.ANALYTICS_SHIP_TARGET_HOURS
    target = timedelta(hours=target_h)
    code = f.country_code
    orders = Order.objects.filter(ship_country=code) if code else Order.objects.all()

    by_status = q.orders_by_status(f)                                                            # 1-2
    ship = q.shipping(f)                                                                         # 2-5
    waiting = orders.filter(status=Order.Status.CONFIRMED).aggregate(
        n=Count('pk'), oldest=Min('confirmed_at'),
        late=Count('pk', filter=Q(confirmed_at__lt=now - target)))                               # 1

    def late(hist):
        return rollups.hist_count(hist, lo=target_h)
    n_cur = sum(ship['cur'].values())
    n_cmp = sum(ship['cmp'].values()) if cmp is not None else None
    agg = {'n_cur': n_cur, 'late_cur': late(ship['cur']), 'median_cur': _median_hours(ship['cur']),
           'n_cmp': n_cmp, 'late_cmp': late(ship['cmp']) if cmp is not None else None,
           'median_cmp': _median_hours(ship['cmp'])}
    for i, (_, lo, hi) in enumerate(SHIP_BUCKETS):
        agg[f'b{i}'] = rollups.hist_count(ship['cur'], lo, hi)
    per_day = ship['per_day']
    names = set(ship['carrier_ship']) | set(ship['carrier_transit'])
    carriers = sorted(({'carrier__name': name, 'n': sum(ship['carrier_ship'].get(name, {}).values()),
                        'late': late(ship['carrier_ship'].get(name, {})),
                        'median': _median_hours(ship['carrier_ship'].get(name, {})),
                        'delivered': sum(ship['carrier_transit'].get(name, {}).values()),
                        'transit_median': _median_hours(ship['carrier_transit'].get(name, {}))}
                       for name in names), key=lambda c: (-c['n'], c['carrier__name'] or '~'))

    on_time = pct(agg['n_cur'] - agg['late_cur'], agg['n_cur'])
    on_time_cmp = pct(agg['n_cmp'] - agg['late_cmp'], agg['n_cmp']) if cmp is not None else None
    oldest_h = hours(now - waiting['oldest']) if waiting['oldest'] else None
    kpis = [
        _kpi('Waiting to ship', waiting['n'], 'int', None,
             note=_age_note(oldest_h)),
        _kpi('Shipped', agg['n_cur'], 'int', delta(agg['n_cur'], agg.get('n_cmp'))),
        _kpi('Shipped on time', on_time, 'pct', delta(on_time, on_time_cmp, kind='pts'),
             note=f'under {settings.ANALYTICS_SHIP_TARGET_HOURS} h from payment'),
        _kpi('Median time to ship', agg['median_cur'], 'hours',
             delta(agg['median_cur'], agg['median_cmp'], kind='abs', good='down')),
        _kpi('Late in the queue', waiting['late'], 'int', None,
             note=f'paid over {settings.ANALYTICS_SHIP_TARGET_HOURS} h ago, not shipped'),
    ]
    labels = dict(Order.Status.choices)
    pipeline = [{'status': s, 'label': labels[s], 'detail': d, 'n': by_status.get(s, 0)} for s, d in PIPELINE]
    exits = [{'status': s, 'label': labels[s], 'n': by_status.get(s, 0)} for s in EXITS]
    w_labels, late_w = bucket_weeks(cur, per_day, 'late')
    _, total_w = bucket_weeks(cur, per_day, 'n')
    on_time_w = [t - lt for t, lt in zip(total_w, late_w, strict=True)]
    charts = {'weekly': chart('stacked', w_labels, [
        {'name': 'Shipped on time', 'values': on_time_w, 'slot': 1, 'type': 'bar'},
        {'name': f'Late ({settings.ANALYTICS_SHIP_TARGET_HOURS} h or more)', 'values': late_w, 'slot': 2,
         'type': 'bar'}],
        summary=f'Orders shipped per week, on time and late, {len(w_labels)} weeks.')}
    shipped_n = agg['n_cur']
    buckets = [{'label': lbl, 'n': agg[f'b{i}'], 'pct': pct(agg[f'b{i}'], shipped_n), 'late': lo >= 48}
               for i, (lbl, lo, _hi) in enumerate(SHIP_BUCKETS)]
    top_b = max((b['n'] for b in buckets), default=0)
    for b in buckets:
        b['bar'] = round(b['n'] / top_b * 100, 1) if top_b else 0
    carrier_rows = [{'name': c['carrier__name'] or 'No carrier recorded', 'n': c['n'],
                     'on_time': pct(c['n'] - c['late'], c['n']), 'median': c['median'],
                     'delivered': c['delivered'], 'transit': c['transit_median']} for c in carriers]
    tables = [
        Table('pipeline', 'Orders placed this period by current status', [Column('Status'), Column('Orders', 'int')],
              [[p['label'], p['n']] for p in pipeline] + [[e['label'], e['n']] for e in exits]),
        Table('weekly', 'Orders shipped per week', [Column('Week starting'), Column('On time', 'int'),
                                                    Column('Late', 'int')],
              [list(r) for r in zip(w_labels, on_time_w, late_w, strict=True)]),
        Table('ship-time', 'Time from payment to shipping', [Column('Time'), Column('Orders', 'int'),
                                                             Column('Share %', 'pct')],
              [[b['label'], b['n'], b['pct']] for b in buckets]),
        Table('carriers', 'Carriers', [Column('Carrier'), Column('Shipped', 'int'), Column('On time %', 'pct'),
                                       Column('Median hours to ship', 'hours'), Column('Delivered in period', 'int'),
                                       Column('Median transit hours', 'hours')],
              [[c['name'], c['n'], c['on_time'], c['median'], c['delivered'], c['transit']] for c in carrier_rows]),
    ]
    return {'kpis': kpis, 'pipeline': pipeline, 'exits': exits, 'charts': charts, 'buckets': buckets,
            'carriers': carrier_rows, 'waiting': waiting, 'tables': tables,
            'target_hours': settings.ANALYTICS_SHIP_TARGET_HOURS}
