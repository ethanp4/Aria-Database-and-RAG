"""place_order charges the promotional price, keeping invariants 1, 2 and 4."""
import uuid
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from accounts.models import ROLE_ADMIN, Account
from orders.models import Order
from orders.pricing import quote
from orders.services import Contact, OutOfStock, place_order
from orders.tests.test_place_order import BC, line, make_product
from payments.gateway import FakeGateway
from payments.models import Payment
from products.models import Promotion


class PromotionCheckoutTests(TestCase):
    def setUp(self):
        self.gw = FakeGateway()
        self.admin = Account.objects.create(username='boss', password_hash='x', account_type=ROLE_ADMIN)
        self.mask = make_product('MASK-1', '40.00', stock=5)
        now = timezone.now()
        self.promo = Promotion.objects.create(
            name='Spring', percent_off=25, created_by=self.admin,
            starts_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=1),
        )
        self.promo.products.add(self.mask)

    def place(self, qty=2, token='tok_ok'):
        return place_order(
            None, [line(self.mask, qty)], contact=Contact('Gina', 'gina@example.com'),
            shipping=BC, billing=BC, shipping_method='STANDARD', payment_token=token, last4='4242',
            method_type='CREDIT_CARD', card_brand='Visa', checkout_token=uuid.uuid4(), gateway=self.gw,
        )

    def test_order_and_payment_use_promotional_price(self):
        order = self.place(2)
        item = order.items.get()
        self.assertEqual(item.unit_price, Decimal('30.00'))
        self.assertEqual(item.line_total, Decimal('60.00'))
        expected = quote(Decimal('60.00'), 'STANDARD', 'CA', 'BC')
        self.assertEqual(order.total_amount, expected.total)
        payment = Payment.objects.get(order=order)
        self.assertEqual(payment.amount, expected.total)
        self.assertEqual(order.status, Order.Status.CONFIRMED)

    def test_ended_promotion_charges_list_price(self):
        Promotion.objects.filter(pk=self.promo.pk).update(is_active=False)
        order = self.place(1)
        self.assertEqual(order.items.get().unit_price, Decimal('40.00'))

    def test_out_of_stock_still_rejected_and_unconfirmed(self):
        with self.assertRaises(OutOfStock):
            self.place(9)
        order = Order.objects.get()
        self.assertEqual(order.status, Order.Status.OUT_OF_STOCK)
        self.mask.refresh_from_db()
        self.assertEqual(self.mask.stock_quantity, 5)
