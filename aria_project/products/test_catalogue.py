"""Catalogue fields (image, cost, size chart, attributes), money/stock rules, promotions."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.sessions.backends.db import SessionStore
from django.db import IntegrityError, transaction
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import ROLE_ADMIN, Account
from cart.cart import Cart
from orders.pricing import current_price, current_prices

from .models import Category, Product, Promotion


def make_admin(username='promo-admin'):
    return Account.objects.create(username=username, password_hash='x', account_type=ROLE_ADMIN)


def make_promo(admin, percent, *, products=(), category=None, start=-1, end=1, active=True):
    now = timezone.now()
    promo = Promotion.objects.create(
        name=f'{percent}% off', percent_off=percent, category=category, created_by=admin,
        starts_at=now + timedelta(days=start), ends_at=now + timedelta(days=end), is_active=active,
    )
    promo.products.set(products)
    return promo


class CatalogueFieldTests(TestCase):
    def test_new_fields_have_safe_defaults(self):
        p = Product.objects.create(sku='F-1', name='Fins', unit_price=Decimal('80.00'))
        p.refresh_from_db()
        self.assertEqual(p.image, '')
        self.assertEqual(p.cost, Decimal('0.00'))
        self.assertIsNone(p.size_chart)
        self.assertEqual(p.attributes, {})

    def test_json_fields_round_trip(self):
        chart = [{'size': 'M', 'eu': '40-41'}, {'size': 'L', 'eu': '42-43'}]
        p = Product.objects.create(
            sku='W-5', name='5 mm wetsuit', unit_price=Decimal('300.00'), cost=Decimal('140.00'),
            image='img/photos/wetsuit.png', size_chart=chart,
            attributes={'thickness_mm': 5, 'colour': 'black'},
        )
        p.refresh_from_db()
        self.assertEqual(p.size_chart, chart)
        self.assertEqual(p.attributes['thickness_mm'], 5)

    def test_db_rejects_negative_price_cost_and_stock(self):
        p = Product.objects.create(sku='N-1', name='Mask', unit_price=Decimal('10.00'))
        for field, value in (('unit_price', Decimal('-0.01')), ('cost', Decimal('-1.00')),
                             ('stock_quantity', -1)):
            with self.subTest(field=field), self.assertRaises(IntegrityError), transaction.atomic():
                Product.objects.filter(pk=p.pk).update(**{field: value})


class ProductFormMinimumTests(TestCase):
    def setUp(self):
        session = self.client.session
        session['account_id'] = make_admin().account_id
        session.save()

    def data(self, **overrides):
        data = {'sku': 'MUG-01', 'name': 'Mug', 'description': '', 'category': '',
                'unit_price': '12.50', 'currency': 'CAD', 'stock_quantity': '8',
                'reorder_level': '3', 'is_active': 'on'}
        data.update(overrides)
        return data

    def test_create_rejects_negative_price_and_stock(self):
        for field in ('unit_price', 'stock_quantity'):
            with self.subTest(field=field):
                r = self.client.post(reverse('products:product_create'), self.data(**{field: '-1'}))
                self.assertEqual(r.status_code, 200)
                self.assertIn(field, r.context['form'].errors)
                self.assertFalse(Product.objects.exists())

    def test_edit_rejects_negative_price(self):
        p = Product.objects.create(sku='MUG-01', name='Mug', unit_price=Decimal('12.50'), stock_quantity=8)
        r = self.client.post(reverse('products:product_edit', args=[p.pk]),
                             self.data(unit_price='-5.00', original_stock='8', original_price='12.50'))
        self.assertEqual(r.status_code, 200)
        self.assertIn('unit_price', r.context['form'].errors)
        p.refresh_from_db()
        self.assertEqual(p.unit_price, Decimal('12.50'))


class PromotionPricingTests(TestCase):
    def setUp(self):
        self.admin = make_admin()
        self.fins_cat = Category.objects.create(name='Fins')
        self.fins = Product.objects.create(sku='FIN-1', name='Fins', unit_price=Decimal('89.99'),
                                           category=self.fins_cat)
        self.mask = Product.objects.create(sku='MSK-1', name='Mask', unit_price=Decimal('40.00'))

    def test_no_promotion_is_list_price(self):
        self.assertEqual(current_price(self.mask), Decimal('40.00'))

    def test_product_promotion_rounds_half_up(self):
        make_promo(self.admin, 15, products=[self.fins])
        # 89.99 * 0.85 = 76.4915
        self.assertEqual(current_price(self.fins), Decimal('76.49'))
        self.assertEqual(current_price(self.mask), Decimal('40.00'))

    def test_category_promotion_applies_to_its_products(self):
        make_promo(self.admin, 10, category=self.fins_cat)
        self.assertEqual(current_price(self.fins), Decimal('80.99'))
        self.assertEqual(current_price(self.mask), Decimal('40.00'))

    def test_inactive_future_and_ended_promotions_ignored(self):
        make_promo(self.admin, 50, products=[self.mask], active=False)
        make_promo(self.admin, 50, products=[self.mask], start=1, end=2)
        make_promo(self.admin, 50, products=[self.mask], start=-3, end=-1)
        self.assertEqual(current_price(self.mask), Decimal('40.00'))

    def test_window_is_start_inclusive_end_exclusive(self):
        promo = make_promo(self.admin, 25, products=[self.mask])
        self.assertEqual(current_price(self.mask, promo.starts_at), Decimal('30.00'))
        self.assertEqual(current_price(self.mask, promo.ends_at), Decimal('40.00'))

    def test_overlapping_promotions_take_largest_discount_not_stacked(self):
        make_promo(self.admin, 10, products=[self.fins])
        make_promo(self.admin, 20, category=self.fins_cat)
        self.assertEqual(current_price(self.fins), Decimal('71.99'))

    def test_bulk_prices_use_one_query(self):
        make_promo(self.admin, 10, products=[self.mask])
        make_promo(self.admin, 20, category=self.fins_cat)
        with self.assertNumQueries(1):
            prices = current_prices([self.fins, self.mask])
        self.assertEqual(prices, {self.fins.pk: Decimal('71.99'), self.mask.pk: Decimal('36.00')})

    def test_db_rejects_out_of_range_percent_and_reversed_window(self):
        now = timezone.now()
        for kw in ({'percent_off': 0}, {'percent_off': 91},
                   {'percent_off': 10, 'ends_at': now - timedelta(days=1)}):
            fields = dict(name='Bad', starts_at=now, ends_at=now + timedelta(days=1), created_by=self.admin)
            fields.update(kw)
            with self.subTest(kw=kw), self.assertRaises(IntegrityError), transaction.atomic():
                Promotion.objects.create(**fields)

    def test_cart_shows_promotional_price(self):
        make_promo(self.admin, 25, products=[self.mask])
        request = RequestFactory().get('/')
        request.session = SessionStore()
        cart = Cart(request)
        cart.add(self.mask.pk, 2)
        [line] = cart.lines()
        self.assertEqual(line.unit_price, Decimal('30.00'))
        self.assertEqual(line.line_total, Decimal('60.00'))
        self.assertEqual(cart.subtotal(), Decimal('60.00'))
