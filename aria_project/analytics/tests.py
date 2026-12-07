"""Analytics: access per role, aggregate correctness on a small fixture built through the real
services (place_order, mark_shipped, refunds), query-count bounds per tab, caching, CSV export,
and the admin pricing writes (Set price with its audit row, Create sale).
"""
import csv
import io
import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import Account
from orders.models import Carrier, Order
from orders.services import AddressData, CheckoutError, Contact, mark_shipped, place_order
from orders.tests.test_views import login
from products.models import Category, PriceChange, Product, Promotion
from products.services import PricingError, SaleInput, StalePrice, create_sale, set_price
from refunds import services as refund_services
from refunds.models import Refund

from . import business, pricing, workload
from .filters import Filters
from .views import csv_cell

ADMIN_TABS = ('analytics:dashboard', 'analytics:sales', 'analytics:refunds', 'analytics:products',
              'analytics:pricing', 'analytics:operations', 'analytics:data', 'analytics:sale_create')
WORKLOAD = ('analytics:workload', 'analytics:team_workload')


def make_account(username, role):
    return Account.objects.create(username=username, password_hash='x', account_type=role)


@dataclass
class Line:
    product: Product
    quantity: int


CA = AddressData('10 Harbour St', None, 'Victoria', 'BC', 'V8W 1P6', 'CA')
US = AddressData('20 Pier Rd', None, 'Seattle', 'WA', '98101', 'US')


def at(moment):
    return mock.patch('django.utils.timezone.now', return_value=moment)


def buy(account, lines, ship, moment, token='tok_ok'):
    with at(moment):
        return place_order(account, lines, contact=Contact('Test Diver', None if account else 'guest@example.com'),
                           shipping=ship, billing=ship, shipping_method='STANDARD', payment_token=token,
                           last4='4242', method_type='CREDIT_CARD', card_brand='Visa',
                           checkout_token=uuid.uuid4())


def kpi(data, label):
    return next(k for k in data['kpis'] if k['label'] == label)


class Fixture(TestCase):
    """Last 30 days: two paid orders (CA fins x2 shipped after 10 h and refunded; US mask x1
    waiting), one declined checkout. The 30 days before: one paid CA order (fins x1)."""

    @classmethod
    def setUpTestData(cls):
        cls.now = timezone.now()
        cls.admin = make_account('boss', 'admin')
        cls.staff = make_account('clerk', 'staff')
        cls.alice = make_account('alice', 'user')
        cls.bob = make_account('bob', 'user')
        cls.carrier = Carrier.objects.first() or Carrier.objects.create(name='Test Post')
        fins_cat = Category.objects.create(name='Test fins')
        mask_cat = Category.objects.create(name='Test masks')
        cls.fins = Product.objects.create(sku='T-FIN', name='Test fins', category=fins_cat,
                                          unit_price=Decimal('100.00'), cost=Decimal('60.00'),
                                          stock_quantity=50, reorder_level=5)
        cls.mask = Product.objects.create(sku='T-MASK', name='Test mask', category=mask_cat,
                                          unit_price=Decimal('40.00'), cost=Decimal('10.00'),
                                          stock_quantity=3, reorder_level=5)
        cls.snorkel = Product.objects.create(sku='T-SNK', name='=cmd|snorkel', category=mask_cat,
                                             unit_price=Decimal('20.00'), cost=Decimal('5.00'),
                                             stock_quantity=0, reorder_level=5)
        now = cls.now
        cls.o_old = buy(cls.alice, [Line(cls.fins, 1)], CA, now - timedelta(days=40))
        cls.o_ca = buy(cls.alice, [Line(cls.fins, 2)], CA, now - timedelta(days=3))
        cls.o_us = buy(cls.bob, [Line(cls.mask, 1)], US, now - timedelta(days=2))
        try:
            buy(None, [Line(cls.fins, 1)], CA, now - timedelta(days=2), token='tok_decline')
        except CheckoutError:
            pass
        with at(now - timedelta(days=3) + timedelta(hours=10)):
            mark_shipped(cls.staff, cls.o_ca.pk, cls.carrier.pk, 'TRK1')
        item = cls.o_ca.items.first()
        with at(now - timedelta(days=1)):
            refund = refund_services.request_refund(cls.alice, cls.o_ca, [(item.pk, 1)], 'wrong_size', '',
                                                    uuid.uuid4())
        with at(now - timedelta(days=1) + timedelta(hours=5)):
            refund.refresh_from_db()
            refund_services.approve(refund, cls.staff, refund.version)
            refund.refresh_from_db()
            refund_services.complete(refund, cls.admin)  # not the approver (separation of duties)
        cls.refund = Refund.objects.get(pk=refund.pk)

    def setUp(self):
        cache.clear()

    def filters(self, **params):
        return Filters.from_query({'period': '30d', 'compare': 'prev', **params}, now=self.now)


class AccessTests(Fixture):
    def test_admin_gets_every_page(self):
        login(self.client, self.admin)
        for name in ADMIN_TABS + WORKLOAD:
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 200)
        self.assertEqual(self.client.get(reverse('analytics:export', args=['sales'])).status_code, 200)
        self.assertEqual(self.client.get(reverse('analytics:set_price', args=[self.fins.pk])).status_code, 200)

    def test_staff_gets_workload_only(self):
        login(self.client, self.staff)
        for name in WORKLOAD:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200)
        for name in ADMIN_TABS:
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 403)
        self.assertEqual(self.client.get(reverse('analytics:export', args=['overview'])).status_code, 403)
        self.assertEqual(self.client.post(reverse('analytics:set_price', args=[self.fins.pk]),
                                          {'new_price': '1.00', 'expected_price': '100.00',
                                           'confirm': '1'}).status_code, 403)

    def test_customer_gets_nothing(self):
        login(self.client, self.alice)
        for name in ADMIN_TABS + WORKLOAD:
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 403)

    def test_anonymous_redirected_to_login(self):
        for name in ADMIN_TABS + WORKLOAD:
            with self.subTest(name=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse('accounts:login'), response.url)

    def test_unknown_tab_is_404(self):
        login(self.client, self.admin)
        self.assertEqual(self.client.get(reverse('analytics:export', args=['nope'])).status_code, 404)
        self.assertEqual(self.client.get(reverse('analytics:data') + '?tab=nope').status_code, 404)

    def test_tabs_are_get_only(self):
        login(self.client, self.admin)
        self.assertEqual(self.client.post(reverse('analytics:dashboard')).status_code, 405)

    def test_no_payment_details_on_any_page(self):
        login(self.client, self.admin)
        for name in ADMIN_TABS + WORKLOAD:
            body = self.client.get(reverse(name)).content.decode()
            self.assertNotIn('4242', body)
            self.assertNotIn('tok_ok', body)


class AggregateTests(Fixture):
    def test_overview_figures(self):
        data = business.overview(self.filters())
        paid = [self.o_ca, self.o_us]
        revenue = sum(o.subtotal + o.shipping_cost for o in paid)
        self.assertEqual(kpi(data, 'Net revenue')['value'], revenue)
        self.assertEqual(kpi(data, 'Orders')['value'], 2)
        cogs = Decimal('60.00') * 2 + Decimal('10.00')
        self.assertEqual(kpi(data, 'Gross profit')['value'], revenue - cogs)
        # prior 30 days: one order -> +100 %
        self.assertEqual(kpi(data, 'Orders')['delta'], {'value': 100.0, 'dir': 'up', 'tone': 'good', 'kind': 'pct'})
        # net profit = gross - refunds (excl. tax) - estimates; the refund is one fins line excl. tax
        refunded = sum(i.amount - i.tax_amount for i in self.refund.items.all())
        self.assertLess(kpi(data, 'Net profit (estimate)')['value'], revenue - cogs - refunded)

    def test_country_filter_uses_shipping_country(self):
        ca = business.overview(self.filters(country='CA'))
        us = business.overview(self.filters(country='US'))
        self.assertEqual(kpi(ca, 'Orders')['value'], 1)
        self.assertEqual(kpi(ca, 'Net revenue')['value'], self.o_ca.subtotal + self.o_ca.shipping_cost)
        self.assertEqual(kpi(us, 'Net revenue')['value'], self.o_us.subtotal + self.o_us.shipping_cost)

    def test_open_refund_counts_follow_the_country_filter(self):
        # B-M3: a high-risk US refund waiting 30 h is not a CA problem
        from analytics import queries
        waiting = Refund.objects.create(order=self.o_us, account=self.bob, payment=self.o_us.confirmed_payment,
                                        amount=Decimal('5.00'), reason='other', idempotency_key=uuid.uuid4(),
                                        risk_level=Refund.RiskLevel.HIGH)
        Refund.objects.filter(pk=waiting.pk).update(created_at=self.now - timedelta(hours=30))
        ca = queries.refund_money_and_open(self.filters(country='CA'), self.now)
        us = queries.refund_money_and_open(self.filters(country='US'), self.now)
        self.assertEqual((ca['open'], ca['open_high_late'], ca['oldest_high']), (0, 0, None))
        self.assertEqual((us['open'], us['open_high_late']), (1, 1))

    def test_refund_lines_say_whether_tax_is_included(self):
        # B-M2: overview subtracts refunds excl. tax; the Refunds tab reports money refunded incl. tax
        overview = business.overview(self.filters())
        self.assertIn('Refunds & returns (excl. tax)', [r['label'] for r in overview['pnl']])
        self.assertEqual(kpi(business.refunds(self.filters()), 'Amount refunded')['note'], 'incl. tax')

    def test_sales_payment_success_counts_declines(self):
        data = business.sales(self.filters())
        self.assertEqual(kpi(data, 'Orders')['value'], 2)
        self.assertEqual(kpi(data, 'Payment success')['value'], 66.7)   # 2 paid of 3 attempts

    def test_refunds_figures(self):
        data = business.refunds(self.filters())
        self.assertEqual(kpi(data, 'Refunds requested')['value'], 1)
        self.assertEqual(kpi(data, 'Amount refunded')['value'], self.refund.amount)
        self.assertEqual(kpi(data, 'Median time to decide')['value'], 5.0)
        self.assertEqual(kpi(data, 'Refund rate')['value'], 50.0)       # 1 refund / 2 paid orders

    def declined_payout(self):
        """A refund staff approved whose payout the provider refused (T17 state)."""
        r = Refund.objects.create(order=self.o_us, account=self.bob, payment=self.o_us.confirmed_payment,
                                  amount=Decimal('5.00'), reason='other', idempotency_key=uuid.uuid4(),
                                  status=Refund.Status.PAYOUT_DECLINED, decided_by=self.staff,
                                  decided_at=self.now - timedelta(hours=2))
        Refund.objects.filter(pk=r.pk).update(created_at=self.now - timedelta(hours=3))
        return r

    def test_refund_decisions_add_up_with_a_declined_payout(self):
        # B-I1: a payout the provider refused is its own decision row, so the shares sum to 100 %
        self.declined_payout()
        data = business.refunds(self.filters())
        self.assertEqual(data['requested'], 2)
        self.assertEqual(sum(d['n'] for d in data['decisions']), data['requested'])
        row = next(d for d in data['decisions'] if d['label'] == 'Payout declined')
        self.assertEqual((row['n'], row['tone'], row['pct']), (1, 'warning', 50.0))

    def test_attention_flags_declined_payouts_and_unreleased_holds(self):
        from payments.models import Payment
        followups = reverse('payments:followups')
        quiet = business.overview(self.filters())
        self.assertNotIn(followups, [i['url'] for i in quiet['attention']])
        self.declined_payout()
        held = Payment.objects.get(status=Payment.Status.DECLINED)     # the declined checkout
        Payment.objects.filter(pk=held.pk).update(status=Payment.Status.VOID_FAILED)
        cache.clear()
        items = [i for i in business.overview(self.filters())['attention'] if i['url'] == followups]
        titles = [i['title'] for i in items]
        self.assertIn('1 refund payout declined by the provider', titles)
        self.assertIn('1 card authorization not released', titles)
        # money owed or held is not a country question: shown whatever the filter
        ca = business.overview(self.filters(country='CA'))['attention']
        self.assertEqual(len([i for i in ca if i['url'] == followups]), 2)
        # a hold an admin reconciled no longer needs attention
        Payment.objects.filter(pk=held.pk).update(reconciled_at=self.now)
        cache.clear()
        titles = [i['title'] for i in business.overview(self.filters())['attention']]
        self.assertNotIn('1 card authorization not released', titles)

    def test_products_figures(self):
        data = business.products(self.filters())
        self.assertEqual(kpi(data, 'Out of stock')['value'], 1)        # snorkel
        self.assertEqual(kpi(data, 'Below reorder point')['value'], 1)  # mask: 2 left, reorder at 5
        value = sum(p.stock_quantity * p.cost for p in Product.objects.filter(is_active=True))
        self.assertEqual(kpi(data, 'Inventory value')['value'], value)

    def test_operations_figures(self):
        data = business.operations(self.filters())
        self.assertEqual(kpi(data, 'Shipped')['value'], 1)
        # shipped 10 h after payment: hourly buckets, interpolated within the hour [10, 11)
        self.assertEqual(kpi(data, 'Median time to ship')['value'], 10.5)
        self.assertEqual(kpi(data, 'Shipped on time')['value'], 100.0)
        self.assertEqual(kpi(data, 'Waiting to ship')['value'], 2)      # the US order and the old one

    def test_pricing_margin_and_suggestions(self):
        self.assertEqual(pricing.margin_pct(Decimal('100.00'), Decimal('60.00')), 40.0)
        self.assertIsNone(pricing.margin_pct(Decimal('0.00'), Decimal('1.00')))
        data = pricing.pricing(self.filters())
        self.assertEqual(kpi(data, 'Live promotions')['value'], 0)

    def test_workload_queue_and_team(self):
        mine = workload.my_queue(self.staff, '', self.now)
        self.assertEqual(kpi(mine, 'Awaiting review')['value'], 0)
        self.assertEqual(kpi(mine, 'My median time to decide')['value'], 5.0)
        team = workload.team('7d', '', self.now)
        self.assertEqual(kpi(team, 'Requests received')['value'], 1)
        self.assertEqual(kpi(team, 'Team decisions')['value'], 1)


class ComparisonCoverageTests(Fixture):
    """E2E AN1: data starts ~12 months back, so "same dates last year" is nearly empty and the
    overview showed +27,914 % and "ahead 12 of 12 months". A comparison window with too few days
    with orders shows "No comparison data" instead of a percentage."""

    def test_previous_period_with_data_is_kept(self):
        f = self.filters()                       # prior 30 days: 1 day with orders vs 2 now
        business.apply_comparison_coverage(f)
        self.assertFalse(f.comparison_missing)
        self.assertIsNotNone(f.comparison)

    def test_empty_last_year_is_no_comparison(self):
        f = self.filters(compare='yoy')          # nothing a year ago
        business.apply_comparison_coverage(f)
        self.assertTrue(f.comparison_missing)
        self.assertIsNone(f.comparison)
        self.assertIn('no comparison data', f.compare_label)
        self.assertEqual(f.compare_short, '')
        data = business.overview(f)
        self.assertIsNone(kpi(data, 'Net revenue')['delta'])
        self.assertIsNone(kpi(data, 'Orders')['delta'])

    def test_sparse_comparison_is_no_comparison(self):
        # 1 day with orders against 10 now: under half, so no percentage
        for days in range(4, 12):
            buy(self.bob, [Line(self.fins, 1)], US, self.now - timedelta(days=days, hours=1))
        f = self.filters()
        business.apply_comparison_coverage(f)
        self.assertTrue(f.comparison_missing)

    def test_no_comparison_requested_is_not_missing(self):
        f = self.filters(compare='none')
        business.apply_comparison_coverage(f)
        self.assertFalse(f.comparison_missing)

    def test_months_without_last_year_revenue_are_not_counted_as_ahead(self):
        data = business.overview(self.filters(compare='yoy'))
        self.assertTrue(all(m['last_year'] is None for m in data['monthly']))
        self.assertEqual((data['ahead'], data['month_count']), (0, 0))
        # one order on the same dates last year makes that month comparable
        buy(self.bob, [Line(self.fins, 1)], US, self.now - timedelta(days=367))
        data = business.overview(self.filters(compare='yoy'))
        compared = [m for m in data['monthly'] if m['last_year'] is not None]
        self.assertEqual(len(compared), 1)
        self.assertEqual(data['month_count'], 1)

    def test_page_says_no_comparison_data(self):
        login(self.client, self.admin)
        response = self.client.get(reverse('analytics:dashboard') + '?period=30d&compare=yoy')
        self.assertContains(response, 'No comparison data')
        self.assertContains(response, 'no comparison data for')
        self.assertNotContains(response, 'vs last year')
        export = self.client.get(reverse('analytics:export', args=['overview']) + '?period=30d&compare=yoy')
        self.assertIn('no comparison data for', export.content.decode())


class QueryBoundTests(Fixture):
    """Each tab is a fixed number of aggregate queries, whatever the data size."""

    def test_builders_use_a_fixed_number_of_queries(self):
        # each count includes 1 lookup of the daily-rollup coverage (analytics/rollups.py); the
        # tabs that name products add 1 product lookup after aggregating by product id. Operations
        # (no rollups built here): status counts, shipped and delivered histograms, shipped per
        # day, the waiting queue
        for build, n in ((business.overview, 10), (business.sales, 6), (business.refunds, 6),
                         (business.products, 6), (business.operations, 6), (pricing.pricing, 6)):
            f = self.filters()
            with self.subTest(build=build.__name__), self.assertNumQueries(n):
                build(f)
        f = self.filters()
        # promotion results, only when a listed promotion ran: 1 product lookup + 1 aggregate over
        # the rollup days + 1 over the raw edges (here no rollups are built: all raw, so 2)
        start = self.now - timedelta(days=1)
        create_sale(self.admin, SaleInput('Live', 10, start, start + timedelta(days=5), [self.fins.pk], None))
        with self.assertNumQueries(8):
            pricing.pricing(f)
        with self.assertNumQueries(5):
            workload.my_queue(self.staff, '', self.now)
        with self.assertNumQueries(4):
            workload.team('30d', '', self.now)

    def test_query_count_does_not_grow_with_orders(self):
        with CaptureQueriesContext(connection) as before:
            business.overview(self.filters())
        for _ in range(3):
            buy(self.bob, [Line(self.fins, 1)], US, self.now - timedelta(hours=5))
        with CaptureQueriesContext(connection) as after:
            business.overview(self.filters())
        self.assertEqual(len(before), len(after))

    def test_second_request_is_served_from_cache(self):
        login(self.client, self.admin)
        url = reverse('analytics:sales') + '?period=30d'
        with CaptureQueriesContext(connection) as first:
            self.client.get(url)
        with CaptureQueriesContext(connection) as second:
            response = self.client.get(url)
        # 6 sales queries (incl. the rollup coverage and product lookup) + 1 comparison-coverage
        # query, all served from the cache the second time
        self.assertEqual(len(first) - len(second), 7)
        self.assertContains(response, 'refreshes every 10 min')

    def test_cache_key_differs_per_filter(self):
        self.assertNotEqual(self.filters(country='CA').cache_key('sales'),
                            self.filters(country='US').cache_key('sales'))
        self.assertNotEqual(self.filters().cache_key('sales'), self.filters().cache_key('refunds'))


class CsvTests(Fixture):
    def test_export_has_every_table_and_is_attachment(self):
        login(self.client, self.admin)
        response = self.client.get(reverse('analytics:export', args=['sales']) + '?period=30d')
        self.assertEqual(response['Content-Type'], 'text/csv; charset=utf-8')
        self.assertIn('attachment; filename="aria-sales-', response['Content-Disposition'])
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertIn('Sales', rows[0][0])
        flat = [c for r in rows for c in r]
        self.assertIn('Test fins', flat)

    def test_formula_like_text_is_neutralised(self):
        self.assertEqual(csv_cell('=cmd|snorkel'), "'=cmd|snorkel")
        self.assertEqual(csv_cell('-1+2'), "'-1+2")
        self.assertEqual(csv_cell(Decimal('-5.5')), '-5.50')   # numbers stay numbers
        self.assertEqual(csv_cell(None), '')

    def test_product_name_with_formula_is_escaped_in_export(self):
        login(self.client, self.admin)
        body = self.client.get(reverse('analytics:export', args=['products'])).content.decode()
        self.assertIn("'=cmd|snorkel", body)
        self.assertNotIn(',=cmd|snorkel', body)


class SetPriceTests(Fixture):
    def url(self):
        return reverse('analytics:set_price', args=[self.fins.pk])

    def post(self, new, expected='100.00', confirm=True):
        data = {'new_price': new, 'expected_price': expected}
        if confirm:
            data['confirm'] = '1'
        return self.client.post(self.url(), data)

    def setUp(self):
        super().setUp()
        login(self.client, self.admin)

    def test_without_confirmation_nothing_is_saved(self):
        response = self.post('120.00', confirm=False)
        self.assertEqual(response.status_code, 200)
        self.fins.refresh_from_db()
        self.assertEqual(self.fins.unit_price, Decimal('100.00'))
        self.assertFalse(PriceChange.objects.exists())

    def test_confirmed_change_saves_price_and_audit_row(self):
        response = self.post('120.00')
        self.assertRedirects(response, reverse('analytics:pricing'))
        self.fins.refresh_from_db()
        self.assertEqual(self.fins.unit_price, Decimal('120.00'))
        change = PriceChange.objects.get()
        self.assertEqual((change.old_price, change.new_price, change.changed_by_id, change.source),
                         (Decimal('100.00'), Decimal('120.00'), self.admin.pk, PriceChange.Source.SET_PRICE))

    def test_stale_price_is_rejected(self):
        response = self.post('120.00', expected='95.00')
        self.assertRedirects(response, self.url())
        self.fins.refresh_from_db()
        self.assertEqual(self.fins.unit_price, Decimal('100.00'))
        self.assertFalse(PriceChange.objects.exists())

    def test_negative_price_is_rejected(self):
        response = self.post('-1.00')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PriceChange.objects.exists())

    def test_service_rules(self):
        with self.assertRaises(PricingError):
            set_price(self.staff, self.fins.pk, Decimal('1.00'), Decimal('100.00'))   # not admin
        with self.assertRaises(PricingError):
            set_price(self.admin, self.fins.pk, Decimal('100.00'), Decimal('100.00'))  # unchanged
        with self.assertRaises(StalePrice):
            set_price(self.admin, self.fins.pk, Decimal('90.00'), Decimal('99.00'))


class CreateSaleTests(Fixture):
    def setUp(self):
        super().setUp()
        login(self.client, self.admin)

    def data(self, **overrides):
        start = timezone.localtime(self.now) + timedelta(days=1)
        data = {'name': 'Test sale', 'percent_off': '20', 'starts_at': f'{start:%Y-%m-%dT%H:%M}',
                'ends_at': f'{start + timedelta(days=7):%Y-%m-%dT%H:%M}', 'scope': 'products',
                'products': [str(self.fins.pk), str(self.mask.pk)], 'category': '',
                'submission_key': str(uuid.uuid4()), 'confirm': '1'}
        data.update(overrides)
        return data

    def post(self, **overrides):
        return self.client.post(reverse('analytics:sale_create'), self.data(**overrides))

    def test_percent_must_be_1_to_90(self):
        for value in ('0', '91'):
            with self.subTest(percent=value):
                response = self.post(percent_off=value)
                self.assertEqual(response.status_code, 400)
                self.assertContains(response, 'Use 1–90% off.', status_code=400)
        self.assertFalse(Promotion.objects.exists())

    def test_end_must_be_after_start(self):
        start = timezone.localtime(self.now) + timedelta(days=2)
        response = self.post(starts_at=f'{start:%Y-%m-%dT%H:%M}',
                             ends_at=f'{start - timedelta(days=1):%Y-%m-%dT%H:%M}')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Promotion.objects.exists())

    def test_preview_first_then_confirm_creates_one(self):
        data = self.data()
        del data['confirm']
        response = self.client.post(reverse('analytics:sale_create'), data)
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.context['preview'])
        self.assertFalse(Promotion.objects.exists())
        response = self.client.post(reverse('analytics:sale_create'), {**data, 'confirm': '1'})
        self.assertRedirects(response, reverse('analytics:pricing'))
        promo = Promotion.objects.get()
        self.assertEqual(promo.percent_off, 20)
        self.assertEqual(set(promo.products.values_list('pk', flat=True)), {self.fins.pk, self.mask.pk})
        self.assertEqual(promo.created_by_id, self.admin.pk)

    def test_double_submit_creates_one_sale(self):
        data = self.data()
        self.client.post(reverse('analytics:sale_create'), data)
        self.client.post(reverse('analytics:sale_create'), data)
        self.assertEqual(Promotion.objects.count(), 1)

    def test_category_scope(self):
        self.post(scope='category', products=[], category=str(self.fins.category_id))
        self.assertEqual(Promotion.objects.get().category_id, self.fins.category_id)

    def test_service_rejects_non_admin(self):
        start = self.now + timedelta(days=1)
        with self.assertRaises(PricingError):
            create_sale(self.staff, SaleInput('x', 10, start, start + timedelta(days=1), [self.fins.pk], None))


class WorkloadPageTests(Fixture):
    def test_queue_lists_open_refund_with_risk_for_staff(self):
        item = self.o_us.items.first()
        Order.objects.filter(pk=self.o_us.pk).update(status=Order.Status.DELIVERED)
        refund_services.request_refund(self.bob, Order.objects.get(pk=self.o_us.pk), [(item.pk, 1)],
                                       'damaged', '', uuid.uuid4())
        login(self.client, self.staff)
        response = self.client.get(reverse('analytics:workload'))
        self.assertContains(response, 'Decide these next')
        self.assertContains(response, 'RF-')

    def test_unknown_reason_filter_is_ignored(self):
        login(self.client, self.staff)
        response = self.client.get(reverse('analytics:team_workload') + '?reason=<script>&period=bogus')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['period'], '7d')
        self.assertEqual(response.context['reason'], '')


class EndSaleTests(Fixture):
    """B-I3: an admin ends a live sale (it stops now) or switches off a scheduled one."""

    def setUp(self):
        super().setUp()
        login(self.client, self.admin)
        now = timezone.now()
        self.live = Promotion.objects.create(name='Fin week', percent_off=20, created_by=self.admin,
                                             starts_at=now - timedelta(days=1), ends_at=now + timedelta(days=6))
        self.live.products.add(self.fins)
        self.scheduled = Promotion.objects.create(name='Mask month', percent_off=10, created_by=self.admin,
                                                  starts_at=now + timedelta(days=2),
                                                  ends_at=now + timedelta(days=30))
        self.scheduled.products.add(self.mask)

    def url(self, promo):
        return reverse('analytics:sale_end', args=[promo.pk])

    def test_pricing_tab_offers_end_sale_for_live_and_scheduled_only(self):
        ended = Promotion.objects.create(name='Old sale', percent_off=5, created_by=self.admin,
                                         starts_at=self.now - timedelta(days=9), ends_at=self.now - timedelta(days=8))
        r = self.client.get(reverse('analytics:pricing'))
        self.assertContains(r, self.url(self.live))
        self.assertContains(r, self.url(self.scheduled))
        self.assertNotContains(r, self.url(ended))
        self.assertContains(r, 'id="end-sale-dialog-%d"' % self.live.pk)

    def test_without_confirmation_nothing_changes_and_a_confirm_page_is_shown(self):
        r = self.client.post(self.url(self.live))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Yes, end sale')
        self.assertContains(r, 'Fin week')
        self.live.refresh_from_db()
        self.assertTrue(self.live.ends_at > timezone.now())

    def test_ending_a_live_sale_stops_it_now(self):
        from orders.pricing import _active_promotions as live_promotions  # what the shop prices from
        self.assertIn(self.live, list(live_promotions(timezone.now())))
        r = self.client.post(self.url(self.live), {'confirm': '1'})
        self.assertRedirects(r, reverse('analytics:pricing'))
        self.live.refresh_from_db()
        self.assertLessEqual(self.live.ends_at, timezone.now())
        self.assertTrue(self.live.is_active)  # it ran until now: its results still count as Ended
        self.assertNotIn(self.live, list(live_promotions(timezone.now())))
        r = self.client.get(reverse('analytics:pricing'))
        self.assertNotContains(r, self.url(self.live))  # the tab is not served from a stale cache
        row = next(p for p in r.context['promotions'] if p['promotion_id'] == self.live.pk)
        self.assertEqual(row['status'], 'ended')

    def test_ending_a_scheduled_sale_switches_it_off(self):
        ends = self.scheduled.ends_at
        self.client.post(self.url(self.scheduled), {'confirm': '1'})
        self.scheduled.refresh_from_db()
        self.assertFalse(self.scheduled.is_active)
        self.assertEqual(self.scheduled.ends_at, ends)

    def test_second_end_is_a_harmless_no_op(self):
        self.client.post(self.url(self.live), {'confirm': '1'})
        self.live.refresh_from_db()
        first_end = self.live.ends_at
        r = self.client.post(self.url(self.live), {'confirm': '1'}, follow=True)
        self.assertContains(r, 'already ended')
        self.live.refresh_from_db()
        self.assertEqual(self.live.ends_at, first_end)

    def test_guards(self):
        self.assertEqual(self.client.get(self.url(self.live)).status_code, 405)
        self.assertEqual(self.client.post(reverse('analytics:sale_end', args=[999999]), {'confirm': '1'}).status_code,
                         404)
        login(self.client, self.staff)
        self.assertEqual(self.client.post(self.url(self.live), {'confirm': '1'}).status_code, 403)
        self.live.refresh_from_db()
        self.assertGreater(self.live.ends_at, timezone.now())

    def test_service_rejects_non_admin(self):
        from products.services import end_sale
        with self.assertRaises(PricingError):
            end_sale(self.staff, self.live.pk)
