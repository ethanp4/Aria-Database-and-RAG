"""Analytics screens (Figma Data Screen): admin business tabs, their accessible data tables
and CSV export, the admin pricing writes (Create sale, Set price) and the staff refund
workload pages.

Admin tabs are admin-only (@role_required(ROLE_ADMIN)); workload is for staff (and admins
overseeing refunds). Tab figures are cached per tab + filters for
settings.ANALYTICS_CACHE_SECONDS (no invalidation; the page says how fresh it is).
No payment details (token, last 4) are read anywhere here.
"""
import csv
from datetime import date, datetime
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from accounts.models import ROLE_ADMIN, ROLE_STAFF
from accounts.permissions import current_account, role_required
from products.models import Category, Product, Promotion
from products.services import PricingError, SaleAlreadyOver, SaleInput, StalePrice, create_sale, end_sale, set_price
from refunds.models import Refund

from . import business, pricing, rollups, workload
from .filters import COMPARES, COUNTRIES, PERIODS, Filters
from .forms import SaleForm, SetPriceForm

TABS = (
    ('overview', 'Overview', 'analytics:dashboard', business.overview),
    ('sales', 'Sales', 'analytics:sales', business.sales),
    ('refunds', 'Refunds & risk', 'analytics:refunds', business.refunds),
    ('products', 'Products & inventory', 'analytics:products', business.products),
    ('pricing', 'Pricing & promotions', 'analytics:pricing', pricing.pricing),
    ('operations', 'Operations', 'analytics:operations', business.operations),
)
TAB_INFO = {slug: (label, url_name, build) for slug, label, url_name, build in TABS}
TAB_INTRO = {
    'overview': ('Business overview', 'How the whole business is doing: sales, profit, products and customers.'),
    'sales': ('Sales', 'Orders, revenue and checkout health by week.'),
    'refunds': ('Refunds & risk', 'What refunds cost, how fast they are decided and which ones look risky.'),
    'products': ('Products & inventory', 'What to restock first, what sells and what sits on the shelf. Stock is live.'),
    'pricing': ('Pricing & promotions', 'Set prices and run sales with the margin impact in view before anything goes live.'),
    'operations': ('Operations', 'Where orders are, whether they ship on time and how each carrier is doing.'),
}
SALE_KEYS_SESSION = 'analytics_used_sale_keys'
# bumped by the pricing writes (Set price, Create sale, End sale) so the Pricing tab isn't served
# from a cache entry made before the change (the other tabs keep their TTL-only caching)
PRICING_GENERATION_KEY = 'analytics:pricing:generation'
SALE_PICK_LIMIT = 100


def cached(key, build, seconds):
    data = cache.get(key)
    if data is None:
        data = build()
        data['generated_at'] = timezone.now()
        cache.set(key, data, seconds)
    return data


def _filters(request, tab):
    return Filters.from_query(request.GET, default_period='ytd' if tab == 'overview' else 'qtd')


def tab_data(tab, f):
    """The tab's figures (cached). Also decides, once per cache entry, whether the comparison
    window has enough data to compare with (business.apply_comparison_coverage), and sets
    f.comparison_missing from it so the labels match the cached figures."""
    def build():
        business.apply_comparison_coverage(f)
        data = {**TAB_INFO[tab][2](f), 'comparison_missing': f.comparison_missing}
        if tab == 'operations':
            # the pipeline's status snapshot: how many days are live and when it was refreshed
            data.update(status_live_days=rollups.STATUS_LIVE_DAYS, status_refreshed_at=rollups.refreshed_at())
        return data
    extra = str(cache.get(PRICING_GENERATION_KEY, 0)) if tab == 'pricing' else ''
    data = cached(f.cache_key(tab, extra), build, settings.ANALYTICS_CACHE_SECONDS)
    f.comparison_missing = data.get('comparison_missing', False)
    return data


def warm_default_tabs():
    """Rebuild the cached figures of every admin tab for its default filters (what an admin sees
    on opening the tab), so the first visit after the daily rollup refresh doesn't pay the cold
    build. Returns [(tab, seconds)]. Run by `refresh_analytics_rollups` (docs/performance-and-scale.md)."""
    import time
    timings = []
    for tab in TAB_INFO:
        started = time.monotonic()
        f = Filters.from_query({}, default_period='ytd' if tab == 'overview' else 'qtd')
        extra = str(cache.get(PRICING_GENERATION_KEY, 0)) if tab == 'pricing' else ''
        cache.delete(f.cache_key(tab, extra))
        tab_data(tab, f)
        timings.append((tab, time.monotonic() - started))
    return timings


def _shell(tab, f, data):
    title, intro = TAB_INTRO[tab]
    return {
        **data, 'tab': tab, 'tab_title': title, 'tab_intro': intro, 'filters': f,
        'query': f.querystring(),
        'tabs': [(slug, label, url_name) for slug, label, url_name, _ in TABS],
        'periods': PERIODS.items(), 'compares': COMPARES.items(), 'countries': COUNTRIES.items(),
        'cache_minutes': settings.ANALYTICS_CACHE_SECONDS // 60,
    }


def _tab_view(tab):
    @role_required(ROLE_ADMIN)
    @require_GET
    def view(request):
        f = _filters(request, tab)
        return render(request, f'analytics/{tab}.html', _shell(tab, f, tab_data(tab, f)))
    view.__name__ = f'{tab}_view'
    return view


dashboard_view = _tab_view('overview')
sales_view = _tab_view('sales')
refunds_view = _tab_view('refunds')
products_view = _tab_view('products')
pricing_view = _tab_view('pricing')
operations_view = _tab_view('operations')


def _tab_or_404(value):
    tab = value or 'overview'
    if tab not in TAB_INFO:
        raise Http404('No such analytics tab.')
    return tab


# every chart and table of a tab as plain tables (Figma "Accessible analytics data")
@role_required(ROLE_ADMIN)
@require_GET
def data_view(request):
    tab = _tab_or_404(request.GET.get('tab'))
    f = _filters(request, tab)
    return render(request, 'analytics/data.html', _shell(tab, f, tab_data(tab, f)))


# --- CSV ----------------------------------------------------------------------------------

_FORMULA_START = ('=', '+', '-', '@', '\t', '\r')


def csv_cell(value):
    """Raw value for CSV; text that a spreadsheet would run as a formula is prefixed with '."""
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'yes' if value else 'no'
    if isinstance(value, Decimal):
        return f'{value:.2f}'
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, datetime):
        return timezone.localtime(value).strftime('%Y-%m-%d %H:%M')
    if isinstance(value, date):
        return value.isoformat()
    text = str(value)
    return "'" + text if text.startswith(_FORMULA_START) else text


@role_required(ROLE_ADMIN)
@require_GET
def export_view(request, tab):
    tab = _tab_or_404(tab)
    f = _filters(request, tab)
    data = tab_data(tab, f)
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    name = f'aria-{tab}-{f.current.first_day:%Y%m%d}-{f.current.last_day:%Y%m%d}-{f.country}.csv'
    response['Content-Disposition'] = f'attachment; filename="{name}"'
    response['Cache-Control'] = 'no-store'
    writer = csv.writer(response)
    writer.writerow([csv_cell(f'Aria analytics · {TAB_INFO[tab][0]}')])
    writer.writerow([csv_cell(f'{f.period_label} · {f.current.label()} · {f.compare_label} · '
                              f'{f.country_label} · amounts in CAD')])
    for table in data['tables']:
        writer.writerow([])
        writer.writerow([csv_cell(table.title)])
        writer.writerow([csv_cell(c.label) for c in table.columns])
        for row in table.rows:
            writer.writerow([csv_cell(v) for v in row])
        if table.note:
            writer.writerow([csv_cell(table.note)])
    return response


# --- Set price / Create sale / End sale (admin) ---------------------------------------------

def _pricing_changed():
    try:
        cache.incr(PRICING_GENERATION_KEY)
    except ValueError:  # not set yet (or culled)
        cache.set(PRICING_GENERATION_KEY, 1, None)


def _set_price_context(product, form, preview=None):
    return {'product': product, 'form': form, 'facts': pricing.product_facts(product), 'preview': preview}


@role_required(ROLE_ADMIN)
@require_http_methods(['GET', 'POST'])
def set_price_view(request, product_id):
    product = get_object_or_404(Product, pk=product_id)
    if request.method == 'GET':
        form = SetPriceForm(initial={'new_price': product.unit_price, 'expected_price': product.unit_price})
        return render(request, 'analytics/set_price.html', _set_price_context(product, form))
    form = SetPriceForm(request.POST)
    if not form.is_valid():
        return render(request, 'analytics/set_price.html', _set_price_context(product, form), status=400)
    new_price = form.cleaned_data['new_price']
    if request.POST.get('confirm') != '1':
        # without JS (or if the dialog was skipped): show what will change and ask again
        preview = {'new_price': new_price, 'margin': pricing.margin_pct(new_price, product.cost)}
        return render(request, 'analytics/set_price.html', _set_price_context(product, form, preview))
    try:
        change = set_price(current_account(request), product.pk, new_price, form.cleaned_data['expected_price'])
    except StalePrice as exc:
        messages.error(request, f'The price was changed to CAD {exc.current} by someone else while you were '
                                'editing. Nothing was saved; check the new price and try again.')
        return redirect('analytics:set_price', product_id=product.pk)
    except PricingError as exc:
        form.add_error('new_price', str(exc))
        return render(request, 'analytics/set_price.html', _set_price_context(product, form), status=400)
    _pricing_changed()
    messages.success(request, f'{product.name}: price changed from CAD {change.old_price} to '
                              f'CAD {change.new_price}. The change is logged with your name.')
    return redirect('analytics:pricing')


def _pick_products(request, selected):
    from analytics.queries import slow_movers
    pick = request.GET.get('pick') or request.POST.get('pick') or 'slow'
    category = request.GET.get('category') or ''
    if pick == 'category' and category.isdigit():
        rows = list(Product.objects.filter(is_active=True, category_id=int(category))
                    .order_by('name', 'pk')[:SALE_PICK_LIMIT])
    elif pick == 'all':
        rows = list(Product.objects.filter(is_active=True).order_by('name', 'pk')[:SALE_PICK_LIMIT])
    else:
        pick = 'slow'
        ids = [r['product_id'] for r in slow_movers(timezone.now(), SALE_PICK_LIMIT)['rows']]
        found = {p.pk: p for p in Product.objects.filter(pk__in=ids)}
        rows = [found[i] for i in ids if i in found]
    seen = {p.pk for p in rows}
    extra = [p for p in selected if p.pk not in seen]
    return pick, category, extra + rows


def _when(moment):
    local = timezone.localtime(moment)
    return f'{local:%b} {local.day}, {local:%H:%M}'


@role_required(ROLE_ADMIN)
@require_http_methods(['GET', 'POST'])
def sale_create_view(request):
    preview = None
    if request.method == 'POST':
        form = SaleForm(request.POST)
        selected = []
        if form.is_valid():
            data = form.cleaned_data
            selected = list(data['products']) if data['scope'] == 'products' else []
            key = str(data['submission_key'])
            used = request.session.get(SALE_KEYS_SESSION, [])
            if key in used:
                messages.info(request, 'That sale was already saved. It was not created twice.')
                return redirect('analytics:pricing')
            if request.POST.get('confirm') == '1':
                try:
                    promo = create_sale(current_account(request), SaleInput(
                        name=data['name'], percent_off=data['percent_off'], starts_at=data['starts_at'],
                        ends_at=data['ends_at'], product_ids=[p.pk for p in selected],
                        category_id=data['category'].pk if data['scope'] == 'category' else None))
                except PricingError as exc:
                    form.add_error(None, str(exc))
                else:
                    request.session[SALE_KEYS_SESSION] = (used + [key])[-20:]
                    _pricing_changed()
                    messages.success(request, f'“{promo.name}” saved: {promo.percent_off}% off from '
                                              f'{_when(promo.starts_at)} to {_when(promo.ends_at)}.')
                    return redirect('analytics:pricing')
            else:
                if data['scope'] == 'category':
                    items = list(Product.objects.filter(is_active=True, category=data['category'])
                                 .order_by('name', 'pk')[:SALE_PICK_LIMIT])
                else:
                    items = selected
                rows = pricing.sale_preview(items, data['percent_off'])
                preview = {'rows': rows, 'below_floor': [r for r in rows if r['below_floor']],
                           'capped': data['scope'] == 'category' and len(items) >= SALE_PICK_LIMIT}
        else:
            selected = list(Product.objects.filter(pk__in=[v for v in request.POST.getlist('products')
                                                           if v.isdigit()][:200], is_active=True))
        status = 400 if form.errors else 200
    else:
        form = SaleForm()
        selected, status = [], 200
    pick, category, choices = _pick_products(request, selected)
    selected_ids = {str(p.pk) for p in selected} if request.method == 'POST' else set()
    return render(request, 'analytics/sale_form.html', {
        'form': form, 'preview': preview, 'pick': pick, 'pick_category': category,
        'choices': choices, 'selected_ids': selected_ids,
        'categories': Category.objects.order_by('name'),
        'floor': settings.ANALYTICS_MARGIN_FLOOR_PCT,
    }, status=status)


@role_required(ROLE_ADMIN)
@require_POST
def sale_end_view(request, promotion_id):
    """End a live sale now, or switch off a scheduled one. Needs confirm=1 (the dialog's button);
    without it (no JS) the server shows a confirm page and nothing changes."""
    promotion = get_object_or_404(Promotion, pk=promotion_id)
    if request.POST.get('confirm') != '1':
        status, _ = pricing.promotion_status(
            {'is_active': promotion.is_active, 'starts_at': promotion.starts_at, 'ends_at': promotion.ends_at},
            timezone.now())
        return render(request, 'analytics/sale_end.html', {'promotion': promotion, 'status': status})
    try:
        promotion, outcome = end_sale(current_account(request), promotion.pk)
    except Promotion.DoesNotExist:
        raise Http404
    except SaleAlreadyOver as exc:
        messages.info(request, f'{exc} Nothing changed.')
        return redirect('analytics:pricing')
    _pricing_changed()
    if outcome == 'ended':
        messages.success(request, f'“{promotion.name}” ended at {_when(promotion.ends_at)}. '
                                  'Shoppers see the regular price again.')
    else:
        messages.success(request, f'“{promotion.name}” was switched off before it started.')
    return redirect('analytics:pricing')


# --- staff workload ------------------------------------------------------------------------

def _reason(request):
    value = request.GET.get('reason') or ''
    return value if value in Refund.Reason.values else ''


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_GET
def workload_view(request):
    account = current_account(request)
    reason = _reason(request)
    now = timezone.now()
    data = cached(f'analytics:v1:mine:{account.pk}:{reason}',
                  lambda: workload.my_queue(account, reason, now), settings.ANALYTICS_WORKLOAD_CACHE_SECONDS)
    return render(request, 'analytics/workload.html', {
        **data, 'view': 'mine', 'reason': reason, 'reasons_choices': Refund.Reason.choices,
        'today': now, 'cache_seconds': settings.ANALYTICS_WORKLOAD_CACHE_SECONDS,
    })


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_GET
def team_workload_view(request):
    reason = _reason(request)
    period = request.GET.get('period') if request.GET.get('period') in workload.TEAM_PERIODS else '7d'
    now = timezone.now()
    data = cached(f'analytics:v1:team:{period}:{reason}:{timezone.localdate(now):%Y%m%d}',
                  lambda: workload.team(period, reason, now), settings.ANALYTICS_WORKLOAD_CACHE_SECONDS)
    return render(request, 'analytics/team_workload.html', {
        **data, 'view': 'team', 'reason': reason, 'period': period,
        'periods': [(k, v[0]) for k, v in workload.TEAM_PERIODS.items()],
        'reasons_choices': Refund.Reason.choices, 'today': now,
        'cache_seconds': settings.ANALYTICS_WORKLOAD_CACHE_SECONDS,
    })
