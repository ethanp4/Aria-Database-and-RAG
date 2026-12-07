"""Daily rollups (analytics/rollups.py): every tab built from the rollups equals the same tab
built from the raw orders, the refresh is idempotent and picks up late changes, and a missing
or stale rollup falls back to the raw tables (slower, never wrong)."""
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from accounts.models import Account
from orders.models import Carrier, Order, OrderItem
from payments.models import Payment
from products.models import Category, Product

from . import business, pricing, queries as q, rollups
from .common import PAID_STATUSES
from .filters import Filters
from .models import (DailyCustomerRollup, DailyOrderRollup, DailyProductRollup, DailyShippingRollup,
                     DailyStatusRollup, RollupState)

ADDRESSES = {'CA': ('BC', 'ON'), 'US': ('WA', 'CA')}
# Frozen clock for the fixture tests: data, refresh ("never today") and the assertions all agree on
# what today is, even when the suite crosses midnight. Mid-afternoon, so "today" has orders.
FROZEN_NOW = timezone.make_aware(datetime(2026, 6, 17, 15, 30))


def make_order(n, product_lines, country, region, status, created, account=None):
    subtotal = sum(p.unit_price * qty for p, qty in product_lines)
    order = Order.objects.create(
        account=account,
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


# payment -> shipping times: whole hours (bucket edges), the 48 h target exactly, just under it, days
SHIP_WAITS = [timedelta(hours=10), timedelta(hours=48), timedelta(hours=47, minutes=59), timedelta(hours=72),
              timedelta(hours=130), timedelta(hours=5, minutes=30), timedelta(hours=23, minutes=59, seconds=59),
              timedelta(hours=24)]
TRANSITS = [timedelta(hours=30), timedelta(hours=72), timedelta(hours=1, minutes=1), timedelta(hours=96, minutes=30)]


def ship(order, n, status, carriers, now):
    """Confirmed / shipped / delivered timestamps for paid orders, the carrier, and nothing after `now`."""
    if status not in PAID_STATUSES:
        return
    created = Order.objects.values_list('created_at', flat=True).get(pk=order.pk)
    confirmed = created + timedelta(minutes=n % 3)
    fields = {'confirmed_at': confirmed}
    shipped = confirmed + SHIP_WAITS[n % len(SHIP_WAITS)]
    if status != Order.Status.CONFIRMED and shipped < now:
        fields.update(shipped_at=shipped, carrier=carriers[n % len(carriers)])
        delivered = shipped + TRANSITS[n % len(TRANSITS)]
        if status in (Order.Status.DELIVERED, Order.Status.REFUNDED) and delivered < now:
            fields['delivered_at'] = delivered
    Order.objects.filter(pk=order.pk).update(**fields)


class RollupFixture(TestCase):
    """~80 days of orders, both countries, paid / declined / sold-out / pending statuses, orders
    at the very start and end of days, and a few today (never rolled up); signed-in customers
    (new and old accounts, repeat buyers) and guests; shipping and delivery times across hour
    edges, three carriers and none, some shipped or delivered today."""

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
        carriers = [Carrier.objects.create(name='R post'), Carrier.objects.create(name='R express'), None,
                    Carrier.objects.create(name='R freight')]
        accounts = []
        for k, joined_days_ago in enumerate((200, 45, 20, 10, 2, 0)):
            account = Account.objects.create(username=f'rollup{k}', password_hash='x')
            Account.objects.filter(pk=account.pk).update(created_at=today - timedelta(days=joined_days_ago, hours=-k))
            accounts.append(account)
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
                account = None if n % 4 == 3 else accounts[(days_ago * 7 + i) % len(accounts)]
                order = make_order(n, lines, country, region, status, created, account)
                ship(order, n, status, carriers, cls.now)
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
        for model in (DailyOrderRollup, DailyProductRollup, DailyShippingRollup, DailyCustomerRollup,
                      DailyStatusRollup):
            self.assertFalse(model.objects.filter(day__gte=timezone.localdate()).exists(), model)
            self.assertTrue(model.objects.exists(), model)

    def test_rollup_totals_equal_raw_order_totals(self):
        paid = Order.objects.filter(status__in=PAID_STATUSES, created_at__lt=rollups.day_start(timezone.localdate()))
        self.assertEqual(sum(DailyOrderRollup.objects.values_list('paid', flat=True)), paid.count())
        self.assertEqual(sum(DailyOrderRollup.objects.values_list('collected', flat=True)),
                         sum(paid.values_list('total_amount', flat=True)))
        self.assertEqual(sum(DailyProductRollup.objects.values_list('units', flat=True)),
                         sum(OrderItem.objects.filter(order__in=paid).values_list('quantity', flat=True)))
        signed_in = paid.filter(account__isnull=False)
        self.assertEqual(sum(DailyCustomerRollup.objects.values_list('orders', flat=True)), signed_in.count())
        self.assertEqual(DailyCustomerRollup.objects.values('account').distinct().count(),
                         signed_in.values('account').distinct().count())
        before_today = rollups.day_start(timezone.localdate())
        shipped = Order.objects.filter(shipped_at__lt=before_today, confirmed_at__isnull=False)
        delivered = Order.objects.filter(delivered_at__lt=before_today, shipped_at__isnull=False,
                                         confirmed_at__isnull=False)
        self.assertGreater(shipped.count(), 20)
        self.assertGreater(delivered.count(), 10)
        self.assertEqual(sum(DailyShippingRollup.objects.values_list('shipped', flat=True)), shipped.count())
        self.assertEqual(sum(DailyShippingRollup.objects.values_list('delivered', flat=True)), delivered.count())
        late = sum(1 for o in shipped if o.shipped_at - o.confirmed_at >= timedelta(hours=48))
        self.assertEqual(sum(DailyShippingRollup.objects.filter(hours__gte=48).values_list('shipped', flat=True)),
                         late)

    def test_each_query_matches_raw(self):
        for params in self.cases():
            with self.subTest(params=params):
                raw, rolled = self.both(lambda f: q.orders_by_day(f, [f.current, f.requested_comparison, f.last_year]),
                                        params)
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
                raw, rolled = self.both(q.customers, params)
                self.assertEqual(raw, rolled)
                raw, rolled = self.both(q.shipping, params)
                self.assertEqual(raw, rolled)
                raw, rolled = self.both(q.orders_by_status, params)
                self.assertEqual(raw, rolled)

    def test_customer_and_shipping_figures_match_a_plain_scan(self):
        """The raw path itself (rollups off) against a direct count of the fixture's orders."""
        f = self.filters(period='30d')
        cur = f.current
        with override_settings(ARIA_ANALYTICS_ROLLUPS=False):
            buyers = q.customers(f)
            stats = q.shipping(f)
            by_status = q.orders_by_status(f)
        paid = Order.objects.filter(status__in=PAID_STATUSES, account__isnull=False,
                                    created_at__gte=cur.start, created_at__lt=cur.end)
        per = {}
        for o in paid.select_related('account'):
            per.setdefault(o.account_id, []).append(o)
        self.assertEqual(buyers['active'], len(per))
        self.assertEqual(buyers['repeat'], sum(1 for v in per.values() if len(v) >= 2))
        self.assertEqual(buyers['new'], sum(1 for v in per.values() if v[0].account.created_at >= cur.start))
        shipped = [o for o in Order.objects.filter(shipped_at__gte=cur.start, shipped_at__lt=cur.end,
                                                   confirmed_at__isnull=False)]
        self.assertEqual(sum(stats['cur'].values()), len(shipped))
        self.assertEqual(sum(sum(h.values()) for h in stats['carrier_ship'].values()), len(shipped))
        self.assertEqual(sum(r['late'] for r in stats['per_day'].values()),
                         sum(1 for o in shipped if o.shipped_at - o.confirmed_at >= timedelta(hours=48)))
        in_window = Order.objects.filter(created_at__gte=cur.start, created_at__lt=cur.end)
        for status in Order.Status.values:
            self.assertEqual(by_status.get(status, 0), in_window.filter(status=status).count(), status)

    def test_every_tab_matches_raw(self):
        for params in self.cases():
            for build in (business.overview, business.sales, business.refunds, business.products,
                          business.operations, pricing.pricing):
                with self.subTest(params=params, tab=build.__name__):
                    raw, rolled = self.both(lambda f, build=build: build(business.apply_comparison_coverage(f)), params)
                    self.assertEqual(raw, rolled)

    def test_pipeline_counts_read_old_days_from_the_status_rollup(self):
        """Review fix 2: in production shipped orders stay SHIPPED (nothing records delivery), so the
        pipeline can't count "moving" statuses live over the period. Days before the last
        STATUS_LIVE_DAYS come from the status rollup; only those recent days read orders."""
        Order.objects.filter(status=Order.Status.DELIVERED).update(status=Order.Status.SHIPPED)  # SHIPPED-dominant
        call_command('refresh_analytics_rollups', verbosity=0)   # the last 90 days are re-checked
        cutoff = rollups.day_start(timezone.localdate() - timedelta(days=rollups.STATUS_LIVE_DAYS))
        for params in self.cases():
            with self.subTest(params=params):
                raw, rolled = self.both(q.orders_by_status, params)
                self.assertEqual(raw, rolled)
                self.assertNotIn(Order.Status.DELIVERED, rolled)
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as ctx:
            q.orders_by_status(self.filters(period='12m'))
        on_orders = [x['sql'] for x in ctx.captured_queries if 'FROM "orders"' in x['sql']]
        self.assertEqual(len(on_orders), 1)
        self.assertIn(f'"orders"."created_at" >= \'{cutoff.isoformat()}\'', on_orders[0])

    def test_pipeline_staleness_bound(self):
        """Status changes: within STATUS_LIVE_DAYS exact at once; older, within STATUS_RECHECK_DAYS,
        exact after the next daily refresh; older than that, only after --rebuild."""
        def counts():
            return self.both(q.orders_by_status, {'period': '12m'})

        def move(days_ago):
            order = (Order.objects.filter(status=Order.Status.CONFIRMED,
                                          created_at__lt=rollups.day_start(timezone.localdate() - timedelta(days=days_ago - 1)),
                                          created_at__gte=rollups.day_start(timezone.localdate() - timedelta(days=days_ago)))
                     .first())
            self.assertIsNotNone(order, days_ago)
            Order.objects.filter(pk=order.pk).update(status=Order.Status.SHIPPED)
        move(3)
        raw, rolled = counts()
        self.assertEqual(raw, rolled)
        move(9)
        raw, rolled = counts()
        self.assertEqual(rolled[Order.Status.SHIPPED] + 1, raw[Order.Status.SHIPPED])
        call_command('refresh_analytics_rollups', verbosity=0)
        raw, rolled = counts()
        self.assertEqual(raw, rolled)
        with mock.patch.object(rollups, 'STATUS_RECHECK_DAYS', 5):
            move(9)
            call_command('refresh_analytics_rollups', verbosity=0)
            raw, rolled = counts()
            self.assertEqual(rolled[Order.Status.SHIPPED] + 1, raw[Order.Status.SHIPPED])
        call_command('refresh_analytics_rollups', '--rebuild', verbosity=0)
        raw, rolled = counts()
        self.assertEqual(raw, rolled)

    def test_operations_and_overview_query_counts_are_fixed(self):
        # operations: coverage, status (rollup + live/raw), shipping (2 rollup + 3 raw), waiting queue;
        # overview: coverage, orders (2), products (2 + lookup), refunds, stock, slow movers,
        # customers (rollup and raw in one query), flags, unreleased holds
        for build, n in ((business.operations, 9), (business.overview, 12)):
            with self.subTest(build=build.__name__), self.assertNumQueries(n):
                build(self.filters(period='12m'))

    def test_refresh_is_idempotent(self):
        before = list(DailyOrderRollup.objects.order_by('day', 'ship_country', 'ship_region').values())
        products_before = list(DailyProductRollup.objects.order_by('day', 'ship_country', 'product').values(
            'day', 'ship_country', 'product', 'units', 'revenue'))
        shipping_before = sorted(DailyShippingRollup.objects.values_list('day', 'ship_country', 'carrier', 'hours',
                                                                         'shipped', 'delivered'), key=str)
        customers_before = sorted(DailyCustomerRollup.objects.values_list('day', 'ship_country', 'account', 'orders',
                                                                          'joined'), key=str)
        call_command('refresh_analytics_rollups', '--days', '30', verbosity=0)
        call_command('refresh_analytics_rollups', verbosity=0)
        self.assertEqual(shipping_before, sorted(DailyShippingRollup.objects.values_list(
            'day', 'ship_country', 'carrier', 'hours', 'shipped', 'delivered'), key=str))
        self.assertEqual(customers_before, sorted(DailyCustomerRollup.objects.values_list(
            'day', 'ship_country', 'account', 'orders', 'joined'), key=str))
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
        DailyShippingRollup.objects.filter(day__gt=timezone.localdate() - timedelta(days=20)).delete()
        DailyCustomerRollup.objects.filter(day__gt=timezone.localdate() - timedelta(days=20)).delete()
        for build in (business.overview, business.sales, business.products, business.operations):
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


class OperationsSnapshotLabelTests(RollupFixture):
    """B-M5 / C-M3: the pipeline caption says how many days are live (rollups.STATUS_LIVE_DAYS)
    and when the status snapshot was last refreshed, so a stopped nightly job is visible."""

    def page(self):
        from django.core.cache import cache
        from orders.tests.test_views import login
        cache.clear()
        admin = Account.objects.create(username='snap-admin', password_hash='x', account_type='admin')
        login(self.client, admin)
        return self.client.get('/analytics/operations/')

    def test_caption_names_the_live_days_and_the_last_refresh(self):
        call_command('refresh_analytics_rollups', '--rebuild', '--no-warm', verbosity=0)
        refreshed = RollupState.objects.get().refreshed_at
        page = self.page()
        self.assertContains(page, f'orders placed over {rollups.STATUS_LIVE_DAYS} days ago as of the last refresh')
        self.assertContains(page, timezone.localtime(refreshed).strftime('%b %-d'))

    def test_never_refreshed_says_everything_is_live(self):
        RollupState.objects.all().delete()
        page = self.page()
        self.assertContains(page, 'all counted live (no daily refresh yet)')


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


class ComparisonWindowTests(TestCase):
    """B-M1: a period that ends now (today in progress) is compared with the same elapsed time, its
    comparison ending at the same time of day, and the label says so; whole-day custom ranges are
    compared with whole days."""

    def filters(self, now=FROZEN_NOW, **params):
        return Filters.from_query(params, now=now)

    def test_previous_period_ends_at_the_same_time_of_day(self):
        for period in ('30d', 'qtd', 'ytd', '12m'):
            with self.subTest(period=period):
                f = self.filters(period=period, compare='prev')
                cur, cmp = f.current, f.comparison
                self.assertEqual(cmp.end - cmp.start, cur.end - cur.start)
                self.assertEqual(cmp.end, cur.start - (cur.start - cmp.start) + (cur.end - cur.start))
                self.assertEqual(timezone.localtime(cmp.end).time(), timezone.localtime(cur.end).time())
                self.assertIn('same time of day', f.compare_label)

    def test_last_year_ends_at_the_same_time_of_day(self):
        f = self.filters(period='30d', compare='yoy')
        self.assertEqual(f.comparison.end, FROZEN_NOW.replace(year=FROZEN_NOW.year - 1))
        self.assertEqual(f.comparison.start, f.current.start.replace(year=FROZEN_NOW.year - 1))
        self.assertIn('same time of day', f.compare_label)

    def test_whole_day_ranges_compare_whole_days(self):
        f = self.filters(period='custom', **{'from': '2026-05-01', 'to': '2026-05-10'}, compare='prev')
        self.assertEqual((f.comparison.first_day.isoformat(), f.comparison.last_day.isoformat()),
                         ('2026-04-21', '2026-04-30'))
        self.assertEqual(f.comparison.end, f.current.start)
        self.assertNotIn('same time of day', f.compare_label)

    @override_settings(TIME_ZONE='America/Toronto')
    def test_same_wall_clock_time_across_a_daylight_saving_change(self):
        now = timezone.make_aware(datetime(2026, 3, 20, 15, 30))   # DST began March 8
        f = self.filters(now=now, period='30d', compare='prev')
        self.assertEqual(timezone.localtime(f.comparison.end).replace(tzinfo=None), datetime(2026, 2, 18, 15, 30))

    def test_comparison_totals_stop_at_the_same_time_of_day(self):
        category = Category.objects.create(name='W fins')
        fins = Product.objects.create(sku='W-FIN', name='W fins', category=category, unit_price=Decimal('100.00'),
                                      cost=Decimal('60.00'), stock_quantity=50, reorder_level=5)
        same_time = FROZEN_NOW - timedelta(days=30)        # the comparison's last moment
        make_order(1, [(fins, 1)], 'CA', 'BC', Order.Status.CONFIRMED, same_time - timedelta(hours=1))
        make_order(2, [(fins, 1)], 'CA', 'BC', Order.Status.CONFIRMED, same_time + timedelta(hours=1))  # later that day
        make_order(3, [(fins, 1)], 'CA', 'BC', Order.Status.CONFIRMED, FROZEN_NOW - timedelta(hours=5))
        with mock.patch('django.utils.timezone.now', return_value=FROZEN_NOW):
            call_command('refresh_analytics_rollups', '--rebuild', '--no-warm', verbosity=0)
        for flag in (True, False):
            with self.subTest(rollups=flag), override_settings(ARIA_ANALYTICS_ROLLUPS=flag):
                f = business.apply_comparison_coverage(self.filters(period='30d', compare='prev'))
                self.assertEqual(q.paid_order_counts(f), {'cur': 1, 'cmp': 1})
                orders = next(k for k in business.sales(f)['kpis'] if k['label'] == 'Orders')
                self.assertEqual((orders['value'], orders['delta']['dir']), (1, 'flat'))
                net = next(k for k in business.overview(f)['kpis'] if k['label'] == 'Net revenue')
                self.assertEqual(net['delta']['dir'], 'flat')


class PeriodStartsAtMidnightTests(TestCase):
    """Review fix 6: at exactly 00:00 on a period's first day the current window is empty; every tab
    still builds, from the rollups and raw."""

    def test_every_tab_builds_at_midnight_on_new_years_day(self):
        now = timezone.make_aware(datetime(2027, 1, 1))
        category = Category.objects.create(name='M fins')
        fins = Product.objects.create(sku='M-FIN', name='M fins', category=category, unit_price=Decimal('100.00'),
                                      cost=Decimal('60.00'), stock_quantity=9)
        buyer = Account.objects.create(username='midnight', password_hash='x')
        make_order(1, [(fins, 1)], 'CA', 'BC', Order.Status.CONFIRMED, now - timedelta(days=3), buyer)
        with mock.patch('django.utils.timezone.now', return_value=now):
            call_command('refresh_analytics_rollups', '--rebuild', '--no-warm', verbosity=0)
            for flag in (True, False):
                for period in ('ytd', 'qtd', '30d', '12m'):
                    with self.subTest(rollups=flag, period=period), override_settings(ARIA_ANALYTICS_ROLLUPS=flag):
                        f = Filters.from_query({'period': period}, now=now)
                        if period in ('ytd', 'qtd'):
                            self.assertEqual(q.customers(f), {'active': 0, 'repeat': 0, 'new': 0})
                        for build in (business.overview, business.sales, business.refunds, business.products,
                                      business.operations, pricing.pricing):
                            build(business.apply_comparison_coverage(Filters.from_query({'period': period}, now=now)))


class OverlappingWindowTests(TestCase):
    """Review fix 1: with compare=prev the comparison and the last-year window can overlap (YTD from
    mid-year; 12 months when a Feb 29 is within two years, where "365 days back" and "a year back"
    differ by a day). Each window's per-day figures are computed on their own: a day that is whole
    in one window and partial in another counts fully in the first and only up to the end in the
    second, from the rollups and raw alike."""

    CASES = [('ytd', datetime(2026, 9, 20, 15, 30)), ('12m', datetime(2028, 3, 10, 15, 30))]

    def check(self, period, naive_now):
        now = timezone.make_aware(naive_now)
        category = Category.objects.create(name=f'O {period}')
        fins = Product.objects.create(sku=f'O-{period}', name='O fins', category=category,
                                      unit_price=Decimal('100.00'), cost=Decimal('60.00'), stock_quantity=99)
        f = Filters.from_query({'period': period, 'compare': 'prev'}, now=now)
        windows = [f.current, f.requested_comparison, f.last_year]
        cmp, ly = windows[1], windows[2]
        self.assertLess(max(cmp.start, ly.start), min(cmp.end, ly.end))   # they do overlap
        n = 0
        for w in windows:
            for edge in (w.start, w.end - timedelta(microseconds=1)):
                day = timezone.localtime(edge).replace(hour=0, minute=0, second=0, microsecond=0)
                for hour in (1, 10, 18, 23):
                    created = day + timedelta(hours=hour)
                    if created < now:
                        n += 1
                        make_order(1000 + n, [(fins, 1)], 'CA', 'BC', Order.Status.CONFIRMED, created)
        with mock.patch('django.utils.timezone.now', return_value=now):
            call_command('refresh_analytics_rollups', '--rebuild', '--no-warm', verbosity=0)
        self.assertEqual(RollupState.objects.get().last_day, timezone.localdate(now) - timedelta(days=1))
        results = {}
        for flag in (True, False):
            with override_settings(ARIA_ANALYTICS_ROLLUPS=flag):
                f = Filters.from_query({'period': period, 'compare': 'prev'}, now=now)
                per_window = q.orders_by_day(f, windows)
                for w, by_day in zip(windows, per_window, strict=True):
                    expected = Order.objects.filter(created_at__gte=w.start, created_at__lt=w.end).count()
                    self.assertEqual(sum(r['paid'] for r in by_day.values()), expected, (flag, w))
                with mock.patch('django.utils.timezone.now', return_value=now):
                    results[flag] = (business.overview(business.apply_comparison_coverage(f)),
                                     business.sales(business.apply_comparison_coverage(f)))
        self.assertEqual(results[True], results[False])

    def test_ytd_in_september(self):
        self.check(*self.CASES[0])

    def test_twelve_months_across_a_leap_day(self):
        self.check(*self.CASES[1])


class HistogramMedianTests(TestCase):
    """Medians of the Operations tab come from hourly histograms ({whole hours: orders}), linearly
    interpolated inside the hour that holds the middle order."""

    def test_median_of_hourly_buckets(self):
        self.assertIsNone(rollups.hist_median({}))
        self.assertEqual(rollups.hist_median({10: 1}), 10.5)
        self.assertEqual(rollups.hist_median({1: 2, 3: 2}), 2.0)
        self.assertEqual(rollups.hist_median({0: 1, 5: 3}), 5 + (2 - 1) / 3)
        self.assertEqual(rollups.hist_median({4: 0, 6: 2}), 6.0 + 0.5)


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


class RollupMigrationTests(SimpleTestCase):
    def test_status_rollup_migration_is_atomic(self):
        """0003 creates a table, so it must be atomic: an interrupted release rolls it back whole
        instead of failing the rerun on "relation already exists". Its indexes are on tables
        created empty in 0002, so plain AddIndex is instant (no CONCURRENTLY needed)."""
        from importlib import import_module
        mod = import_module('analytics.migrations.0003_status_rollup_and_fk_indexes')
        self.assertTrue(mod.Migration.atomic)
        names = [type(op).__name__ for op in mod.Migration.operations]
        self.assertNotIn('AddIndexConcurrently', names)
        self.assertEqual(names.count('AddIndex'), 2)
