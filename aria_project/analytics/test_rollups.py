"""Daily rollups (analytics/rollups.py): every tab built from the rollups equals the same tab
built from the raw orders, the refresh is idempotent and picks up late changes, and a missing
or stale rollup falls back to the raw tables (slower, never wrong)."""
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from orders.models import Order, OrderItem
from payments.models import Payment
from products.models import Category, Product

from . import business, pricing, queries as q, rollups
from .common import PAID_STATUSES
from .filters import Filters
from .models import DailyOrderRollup, DailyProductRollup, RollupState

ADDRESSES = {'CA': ('BC', 'ON'), 'US': ('WA', 'CA')}
# Frozen clock for the fixture tests: data, refresh ("never today") and the assertions all agree on
# what today is, even when the suite crosses midnight. Mid-afternoon, so "today" has orders.
FROZEN_NOW = timezone.make_aware(datetime(2026, 6, 17, 15, 30))


def make_order(n, product_lines, country, region, status, created):
    subtotal = sum(p.unit_price * qty for p, qty in product_lines)
    order = Order.objects.create(
        status=Order.Status.PENDING_PAYMENT, contact_name='Test Diver', contact_email=f'r{n}@example.test',
        ship_line1='1 Reef Rd', ship_city='Town', ship_region=region, ship_postal_code='00000',
        ship_country=country, bill_line1='1 Reef Rd', bill_city='Town', bill_region=region,
        bill_postal_code='00000', bill_country=country, shipping_method='STANDARD',
        subtotal=subtotal, shipping_cost=Decimal('9.00'), tax_amount=Decimal('1.25'),
        total_amount=subtotal + Decimal('10.25'), checkout_token=uuid.uuid4())
    for p, qty in product_lines:
        OrderItem.objects.create(order=order, product=p, quantity=qty, unit_price=p.unit_price,
                                 line_total=p.unit_price * qty)
    payment = None
    if status in PAID_STATUSES:
        payment = Payment.objects.create(order=order, amount=order.total_amount, method_type='CREDIT_CARD',
                                         token='tok_ok', last4='4242', status='CAPTURED',
                                         gateway_ref=f'fake_rollup_{n}')
    Order.objects.filter(pk=order.pk).update(status=status, confirmed_payment=payment, created_at=created)
    return order


class RollupFixture(TestCase):
    """~80 days of orders, both countries, paid / declined / sold-out / pending statuses, orders
    at the very start and end of days, and a few today (never rolled up)."""

    @classmethod
    def setUpClass(cls):
        clock = mock.patch('django.utils.timezone.now', return_value=FROZEN_NOW)
        clock.start()
        cls.addClassCleanup(clock.stop)
        super().setUpClass()

    @classmethod
    def setUpTestData(cls):
        cls.now = timezone.now()
        fins = Category.objects.create(name='R fins')
        masks = Category.objects.create(name='R masks')
        cls.products = [
            Product.objects.create(sku='R-FIN', name='R fins', category=fins, unit_price=Decimal('100.00'),
                                   cost=Decimal('60.00'), stock_quantity=50, reorder_level=5),
            Product.objects.create(sku='R-MASK', name='R mask', category=masks, unit_price=Decimal('40.00'),
                                   cost=Decimal('10.00'), stock_quantity=2, reorder_level=5),
            Product.objects.create(sku='R-NOCAT', name='R strap', category=None, unit_price=Decimal('7.50'),
                                   cost=Decimal('2.00'), stock_quantity=9, reorder_level=1),
        ]
        statuses = [Order.Status.CONFIRMED, Order.Status.SHIPPED, Order.Status.DELIVERED, Order.Status.REFUNDED,
                    Order.Status.PAYMENT_FAILED, Order.Status.OUT_OF_STOCK, Order.Status.PENDING_PAYMENT,
                    Order.Status.CONFIRMED]
        today = timezone.localtime(cls.now).replace(hour=0, minute=0, second=0, microsecond=0)
        n = 0
        for days_ago in range(0, 80, 3):
            for i, status in enumerate(statuses):
                country = 'CA' if (days_ago + i) % 3 else 'US'
                region = ADDRESSES[country][i % 2]
                # first and last microsecond of the day, and the middle
                offset = [timedelta(0), timedelta(hours=23, minutes=59, seconds=59, microseconds=999999),
                          timedelta(hours=12)][i % 3]
                created = today - timedelta(days=days_ago) + offset
                if created >= cls.now:
                    created = cls.now - timedelta(minutes=1 + i)
                lines = [(cls.products[i % 3], 1 + i % 2)] + ([(cls.products[(i + 1) % 3], 2)] if i % 2 else [])
                make_order(n, lines, country, region, status, created)
                n += 1

    def filters(self, **params):
        return Filters.from_query(params, now=self.now)

    def both(self, build, f_params):
        """(raw result, rollup result) of build(filters) for the same filters."""
        with override_settings(ARIA_ANALYTICS_ROLLUPS=False):
            raw = build(self.filters(**f_params))
        with override_settings(ARIA_ANALYTICS_ROLLUPS=True):
            rolled = build(self.filters(**f_params))
        return raw, rolled

    CASES = [{}, {'period': '30d'}, {'period': '30d', 'country': 'CA'}, {'period': '12m'},
             {'period': 'ytd', 'country': 'US'}, {'period': '30d', 'compare': 'none'}]

    def cases(self):
        today = timezone.localdate(self.now)
        custom = {'period': 'custom', 'from': str(today - timedelta(days=40)), 'to': str(today - timedelta(days=5))}
        return self.CASES + [custom]


class RollupEqualsRawTests(RollupFixture):
    def setUp(self):
        call_command('refresh_analytics_rollups', '--rebuild', verbosity=0)

    def test_refresh_builds_every_complete_day_and_never_today(self):
        state = RollupState.objects.get()
        self.assertEqual(state.last_day, timezone.localdate() - timedelta(days=1))
        self.assertEqual(state.first_day, timezone.localdate() - timedelta(days=78))
        self.assertFalse(DailyOrderRollup.objects.filter(day__gte=timezone.localdate()).exists())
        self.assertTrue(DailyProductRollup.objects.exists())

    def test_rollup_totals_equal_raw_order_totals(self):
        paid = Order.objects.filter(status__in=PAID_STATUSES, created_at__lt=rollups.day_start(timezone.localdate()))
        self.assertEqual(sum(DailyOrderRollup.objects.values_list('paid', flat=True)), paid.count())
        self.assertEqual(sum(DailyOrderRollup.objects.values_list('collected', flat=True)),
                         sum(paid.values_list('total_amount', flat=True)))
        self.assertEqual(sum(DailyProductRollup.objects.values_list('units', flat=True)),
                         sum(OrderItem.objects.filter(order__in=paid).values_list('quantity', flat=True)))

    def test_each_query_matches_raw(self):
        for params in self.cases():
            with self.subTest(params=params):
                raw, rolled = self.both(lambda f: q.orders_by_day(f, f.current.start - timedelta(days=400), f.current.end), params)
                self.assertEqual(raw, rolled)
                raw, rolled = self.both(lambda f: sorted(q.items_by_product(f), key=lambda r: r['product_id']), params)
                self.assertEqual(raw, rolled)
                raw, rolled = self.both(lambda f: q.days_with_orders(f, [f.current, f.requested_comparison]), params)
                self.assertEqual(raw, rolled)
                raw, rolled = self.both(q.regions, params)
                self.assertEqual(raw, rolled)
                raw, rolled = self.both(q.paid_order_counts, params)
                self.assertEqual(raw, rolled)
                raw, rolled = self.both(q.sales_and_cost, params)
                self.assertEqual(raw, rolled)
                raw, rolled = self.both(lambda f: q.velocity(f, f.now - timedelta(days=28), f.now), params)
                self.assertEqual(raw, rolled)

    def test_every_tab_matches_raw(self):
        for params in self.cases():
            for build in (business.overview, business.sales, business.refunds, business.products,
                          business.operations, pricing.pricing):
                with self.subTest(params=params, tab=build.__name__):
                    raw, rolled = self.both(lambda f, build=build: build(business.apply_comparison_coverage(f)), params)
                    self.assertEqual(raw, rolled)

    def test_refresh_is_idempotent(self):
        before = list(DailyOrderRollup.objects.order_by('day', 'ship_country', 'ship_region').values())
        products_before = list(DailyProductRollup.objects.order_by('day', 'ship_country', 'product').values(
            'day', 'ship_country', 'product', 'units', 'revenue'))
        call_command('refresh_analytics_rollups', '--days', '30', verbosity=0)
        call_command('refresh_analytics_rollups', verbosity=0)
        after = list(DailyOrderRollup.objects.order_by('day', 'ship_country', 'ship_region').values())
        strip = [{k: v for k, v in r.items() if k != 'id'} for r in before]
        self.assertEqual(strip, [{k: v for k, v in r.items() if k != 'id'} for r in after])
        self.assertEqual(products_before, list(DailyProductRollup.objects.order_by('day', 'ship_country', 'product')
                                               .values('day', 'ship_country', 'product', 'units', 'revenue')))

    def test_refresh_picks_up_a_late_change_in_the_last_days(self):
        pending = Order.objects.filter(status=Order.Status.PENDING_PAYMENT,
                                       created_at__lt=rollups.day_start(timezone.localdate())).order_by('-created_at').first()
        payment = Payment.objects.create(order=pending, amount=pending.total_amount, method_type='CREDIT_CARD',
                                         token='tok_ok', last4='4242', status='CAPTURED', gateway_ref='fake_late')
        Order.objects.filter(pk=pending.pk).update(status=Order.Status.CONFIRMED, confirmed_payment=payment)
        params = {'period': '30d'}
        raw, stale = self.both(lambda f: q.paid_order_counts(f)['cur'], params)
        self.assertEqual(stale + 1, raw)
        call_command('refresh_analytics_rollups', '--days', '5', verbosity=0)
        raw, rolled = self.both(lambda f: q.paid_order_counts(f)['cur'], params)
        self.assertEqual(raw, rolled)

    def test_stale_or_partial_coverage_reads_the_rest_raw(self):
        # the cron stopped 20 days ago: days after last_day come from the raw tables
        RollupState.objects.update(last_day=timezone.localdate() - timedelta(days=20))
        DailyOrderRollup.objects.filter(day__gt=timezone.localdate() - timedelta(days=20)).delete()
        DailyProductRollup.objects.filter(day__gt=timezone.localdate() - timedelta(days=20)).delete()
        for build in (business.overview, business.sales, business.products):
            raw, rolled = self.both(lambda f, build=build: build(business.apply_comparison_coverage(f)), {'period': '30d'})
            self.assertEqual(raw, rolled)
        # the next refresh fills the gap, not just the last 3 days
        call_command('refresh_analytics_rollups', verbosity=0)
        self.assertEqual(RollupState.objects.get().last_day, timezone.localdate() - timedelta(days=1))
        raw, rolled = self.both(lambda f: business.sales(business.apply_comparison_coverage(f)), {'period': '30d'})
        self.assertEqual(raw, rolled)

    def test_unbuilt_rollups_read_raw(self):
        RollupState.objects.all().delete()
        DailyOrderRollup.objects.all().delete()
        raw, rolled = self.both(lambda f: business.overview(business.apply_comparison_coverage(f)), {'period': '12m'})
        self.assertEqual(raw, rolled)


class WarmTabsTests(RollupFixture):
    """C-I4: the daily rollup job leaves every admin tab's default view in the cache."""

    def keys(self):
        from analytics.views import TAB_INFO, PRICING_GENERATION_KEY
        from django.core.cache import cache
        keys = []
        for tab in TAB_INFO:
            f = Filters.from_query({}, default_period='ytd' if tab == 'overview' else 'qtd')
            keys.append(f.cache_key(tab, str(cache.get(PRICING_GENERATION_KEY, 0)) if tab == 'pricing' else ''))
        return keys

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def test_refresh_warms_the_default_tab_caches(self):
        from django.core.cache import cache
        from io import StringIO
        out = StringIO()
        call_command('refresh_analytics_rollups', '--rebuild', stdout=out)
        self.assertIn('Warmed analytics tabs', out.getvalue())
        for key in self.keys():
            self.assertIsNotNone(cache.get(key), key)

    def test_no_warm_and_warm_only(self):
        from django.core.cache import cache
        call_command('refresh_analytics_rollups', '--no-warm', verbosity=0)
        self.assertTrue(all(cache.get(key) is None for key in self.keys()))
        RollupState.objects.all().delete()
        call_command('refresh_analytics_rollups', '--warm-only', verbosity=0)
        self.assertFalse(RollupState.objects.exists())  # no refresh
        self.assertTrue(all(cache.get(key) is not None for key in self.keys()))


class PromotionResultsTests(RollupFixture):
    """B-I4: promotion results read whole days from the product rollup and the partial edges raw,
    and equal a plain scan of the order lines; B-M4: promotions that never ran report nothing."""

    def setUp(self):
        from accounts.models import Account
        from products.models import Promotion
        call_command('refresh_analytics_rollups', '--rebuild', verbosity=0)
        admin = Account.objects.create(username='promo-admin', password_hash='x', account_type='admin')
        today = rollups.day_start(timezone.localdate())
        fins, mask, strap = self.products

        def promo(name, start, end, products=(), category=None, active=True):
            p = Promotion.objects.create(name=name, percent_off=10, created_by=admin, starts_at=start,
                                         ends_at=end, category=category, is_active=active)
            p.products.set(products)
            return p
        self.ended = promo('Ended', today - timedelta(days=40, hours=-13, minutes=-17),
                           today - timedelta(days=5, hours=15), products=[fins])
        self.live = promo('Live by category', today - timedelta(days=20, hours=-6, minutes=-45),
                          self.now + timedelta(days=5), category=mask.category, products=[strap])
        self.off = promo('Switched off', today - timedelta(days=30), today - timedelta(days=2),
                         products=[fins], active=False)
        self.scheduled = promo('Scheduled', self.now + timedelta(days=1), self.now + timedelta(days=9),
                               products=[fins])

    def expected(self, promo, product_ids, country=None):
        end = min(promo.ends_at, self.now)
        qs = OrderItem.objects.filter(order__status__in=PAID_STATUSES, product_id__in=product_ids,
                                      order__created_at__gte=promo.starts_at, order__created_at__lt=end)
        if country:
            qs = qs.filter(order__ship_country=country)
        units = sum(qs.values_list('quantity', flat=True))
        revenue = sum(qs.values_list('line_total', flat=True), Decimal('0'))
        cost = sum((i.quantity * i.product.cost for i in qs.select_related('product')), Decimal('0'))
        return units, revenue, cost

    def results(self, params):
        f = self.filters(**params)
        promos = pricing.pricing(f)['promotions']
        return {p['promotion_id']: p for p in promos}

    def test_results_equal_a_raw_scan_with_and_without_rollups(self):
        fins, mask, strap = self.products
        for params in ({'period': '12m'}, {'period': '12m', 'country': 'CA'}):
            for flag in (True, False):
                with self.subTest(params=params, rollups=flag), override_settings(ARIA_ANALYTICS_ROLLUPS=flag):
                    rows = self.results(params)
                    country = params.get('country')
                    for promo, ids in ((self.ended, [fins.pk]), (self.live, [mask.pk, strap.pk])):
                        units, revenue, cost = self.expected(promo, ids, country)
                        if not country:
                            self.assertGreater(units, 0)
                        self.assertEqual((rows[promo.pk]['units'], rows[promo.pk]['revenue']), (units, revenue))
                        self.assertEqual(rows[promo.pk]['margin'], pricing.pct(revenue - cost, revenue))

    def test_promotions_that_never_ran_report_no_results(self):
        rows = self.results({'period': '12m'})
        for promo in (self.off, self.scheduled):
            self.assertIsNone(rows[promo.pk]['units'])
            self.assertIsNone(rows[promo.pk]['revenue'])

    def test_window_is_clamped_to_the_last_366_days(self):
        old = self.ended
        old.starts_at = self.now - timedelta(days=500)
        old.ends_at = self.now + timedelta(days=1)
        start, end = pricing._promo_window({'starts_at': old.starts_at, 'ends_at': old.ends_at}, self.now)
        self.assertEqual((start, end), (self.now - timedelta(days=366), self.now))


class SplitTests(TestCase):
    def test_whole_covered_days_from_rollup_rest_raw(self):
        day = timezone.localdate() - timedelta(days=10)
        start = rollups.day_start(day) + timedelta(hours=5)
        end = rollups.day_start(day + timedelta(days=5)) + timedelta(hours=2)
        parts = rollups.split(start, end, (day - timedelta(days=30), day + timedelta(days=3)))
        self.assertEqual((parts.first, parts.last), (day + timedelta(days=1), day + timedelta(days=3)))
        self.assertEqual(parts.raw, ((start, rollups.day_start(day + timedelta(days=1))),
                                     (rollups.day_start(day + timedelta(days=4)), end)))

    def test_no_coverage_or_no_whole_day_is_all_raw(self):
        day = timezone.localdate()
        start, end = rollups.day_start(day), rollups.day_start(day) + timedelta(hours=3)
        self.assertEqual(rollups.split(start, end, None).raw, ((start, end),))
        self.assertEqual(rollups.split(start, end, (day - timedelta(days=9), day)).raw, ((start, end),))
