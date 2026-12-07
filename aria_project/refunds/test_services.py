"""Refund domain services (CLAUDE.md invariant 3) and model rules."""
import re
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.utils import timezone

from accounts.models import ROLE_ADMIN, ROLE_CUSTOMER, ROLE_STAFF, Account
from orders.models import Order, OrderItem
from orders.tests.test_models import make_order
from payments.gateway import FakeGateway, GatewayResult, GatewayTimeout
from payments.models import Payment
from products.models import InventoryMovement, Product
from refunds import services
from refunds.models import (
    CUSTOMER_FIELDS, AppendOnlyError, DuplicateRefundFlag, Refund, RefundEvent, RefundItem,
)
from refunds.services import (
    DuplicateRefund, InvalidRefund, InvalidTransition, PayoutPending, RefundGatewayError, StaleRefund,
)


def make_account(username, role=ROLE_CUSTOMER):
    return Account.objects.create(username=username, password_hash='x', account_type=role)


# delivered BC order: 2 x mask @ 50.00 + 1 x fins @ 30.00, shipping 12.00, 12% tax on 142.00.
# BC taxes shipping, so the item tax is 17.04 x 130/142 = 15.60 and the item total 145.60.
def make_paid_order(account, status=Order.Status.DELIVERED, created_days_ago=0, delivered_days_ago=0):
    order = make_order(account=account, subtotal=Decimal('130.00'), shipping_cost=Decimal('12.00'),
                       tax_amount=Decimal('17.04'), total_amount=Decimal('159.04'))
    n = Product.objects.count()
    mask = Product.objects.create(sku=f'MASK-{n}', name='Mask', unit_price=Decimal('50.00'), stock_quantity=3)
    fins = Product.objects.create(sku=f'FINS-{n}', name='Fins', unit_price=Decimal('30.00'), stock_quantity=1)
    order.mask_line = OrderItem.objects.create(order=order, product=mask, quantity=2,
                                               unit_price=Decimal('50.00'), line_total=Decimal('100.00'))
    order.fins_line = OrderItem.objects.create(order=order, product=fins, quantity=1,
                                               unit_price=Decimal('30.00'), line_total=Decimal('30.00'))
    payment = Payment.objects.create(order=order, amount=order.total_amount, method_type='CREDIT_CARD',
                                     token='tok_ok', last4='4242', status='CAPTURED',
                                     gateway_ref=f'fake_tok_ok_{uuid.uuid4().hex}')
    created = timezone.now() - timedelta(days=created_days_ago)
    delivered = timezone.now() - timedelta(days=delivered_days_ago)
    Order.objects.filter(pk=order.pk).update(status=status, confirmed_payment=payment, created_at=created,
                                             shipped_at=delivered, delivered_at=delivered)
    lines = order.mask_line, order.fins_line
    order.refresh_from_db()
    order.mask_line, order.fins_line = lines
    return order


def request(account, order, items, key=None, reason='wrong_size', note=''):
    return services.request_refund(account, order, items, reason, note, key or uuid.uuid4())


class RefundTestBase(TestCase):
    def setUp(self):
        self.alice = make_account('alice')
        self.bob = make_account('bob')
        self.staff = make_account('sam', ROLE_STAFF)
        # approvals in these tests are made by someone other than the issuer (separation of duties)
        self.approver = make_account('max', ROLE_STAFF)
        self.admin = make_account('ada', ROLE_ADMIN)
        self.order = make_paid_order(self.alice)
        self.mask = self.order.mask_line
        self.fins = self.order.fins_line
        self.gw = FakeGateway()

    def approved(self, items=None):
        r = request(self.alice, self.order, items or [(self.mask.pk, 1)])
        return services.approve(r, self.approver, r.version)

    def events(self, refund):
        return list(RefundEvent.objects.filter(refund=refund).order_by('event_id')
                    .values_list('action', 'from_status', 'to_status'))


class RequestRefundTests(RefundTestBase):
    def test_creates_requested_refund_with_server_computed_amount(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)], note='  too small  ')
        r.refresh_from_db()
        self.assertEqual(r.status, Refund.Status.REQUESTED)
        self.assertEqual(r.version, 1)
        self.assertEqual(r.account, self.alice)
        self.assertEqual(r.payment, self.order.confirmed_payment)
        self.assertEqual(r.customer_note, 'too small')
        # 50.00 + its share of the item tax 15.60 * 50/130 = 6.00; no shipping or tax on shipping
        self.assertEqual(r.amount, Decimal('56.00'))
        [item] = r.items.all()
        self.assertEqual((item.order_item, item.quantity, item.amount), (self.mask, 1, Decimal('56.00')))
        self.assertEqual(item.tax_amount, Decimal('6.00'))
        self.assertEqual(r.reference, f'RF-{r.pk:06d}')
        self.assertTrue(r.was_created)
        self.assertEqual(self.events(r), [('requested', '', 'requested')])
        self.assertEqual(RefundEvent.objects.get(refund=r).actor, self.alice)

    def test_items_may_be_a_mapping_and_repeat_lines_are_summed(self):
        r = request(self.alice, self.order, {self.mask.pk: 2, self.fins.pk: 1})
        # 130.00 + the item tax 15.60 (the 1.44 tax on shipping is kept)
        self.assertEqual(r.amount, Decimal('145.60'))
        self.assertEqual(RefundItem.objects.filter(refund=r).count(), 2)

    def test_repeated_lines_are_summed(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1), (self.mask.pk, 1)])
        [item] = r.items.all()
        self.assertEqual(item.quantity, 2)
        self.assertEqual(r.amount, Decimal('112.00'))

    def test_same_idempotency_key_returns_original_refund(self):
        key = uuid.uuid4()
        first = request(self.alice, self.order, [(self.mask.pk, 1)], key=key)
        again = request(self.alice, self.order, [(self.mask.pk, 1)], key=str(key))
        self.assertEqual(again.pk, first.pk)
        self.assertFalse(again.was_created)
        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(RefundEvent.objects.count(), 1)
        self.assertFalse(DuplicateRefundFlag.objects.exists())

    def test_key_reused_by_another_customer_is_rejected(self):
        key = uuid.uuid4()
        request(self.alice, self.order, [(self.mask.pk, 1)], key=key)
        bob_order = make_paid_order(self.bob)
        with self.assertRaises(InvalidRefund):
            request(self.bob, bob_order, [(bob_order.mask_line.pk, 1)], key=key)
        self.assertEqual(Refund.objects.count(), 1)

    def test_different_key_for_items_already_refunded_is_rejected_and_flagged(self):
        first = request(self.alice, self.order, [(self.fins.pk, 1)])
        attempt_key = uuid.uuid4()
        with self.assertRaises(DuplicateRefund) as ctx:
            request(self.alice, self.order, [(self.fins.pk, 1)], key=attempt_key, reason='damaged')
        self.assertEqual(Refund.objects.count(), 1)
        flag = DuplicateRefundFlag.objects.get()
        self.assertEqual(ctx.exception.flag, flag)
        self.assertEqual(flag.matched_refund, first)
        self.assertEqual(flag.order, self.order)
        self.assertEqual(flag.account, self.alice)
        self.assertEqual(flag.reason, DuplicateRefundFlag.Reason.ITEMS_ALREADY_REFUNDED)
        self.assertFalse(flag.reviewed)
        self.assertEqual(flag.attempt['idempotency_key'], str(attempt_key))
        self.assertEqual(flag.attempt['items'], [[self.fins.pk, 1]])
        self.assertEqual(flag.attempt['reason'], 'damaged')

    def test_duplicate_flagged_for_approved_and_refunded_refunds_too(self):
        r = self.approved([(self.fins.pk, 1)])
        with self.assertRaises(DuplicateRefund):
            request(self.alice, self.order, [(self.fins.pk, 1)])
        services.complete(r, self.staff, gateway=self.gw)
        with self.assertRaises(DuplicateRefund):
            request(self.alice, self.order, [(self.fins.pk, 1)])
        # A-M8: one unreviewed flag per (order, matched refund); repeats are counted on it
        flag = DuplicateRefundFlag.objects.get(matched_refund=r)
        self.assertEqual(flag.attempt['repeats'], 1)

    def test_repeated_duplicates_reuse_the_unreviewed_flag_until_it_is_reviewed(self):
        request(self.alice, self.order, [(self.fins.pk, 1)])
        for _ in range(5):
            with self.assertRaises(DuplicateRefund) as ctx:
                request(self.alice, self.order, [(self.fins.pk, 1)])
        flag = DuplicateRefundFlag.objects.get()
        self.assertEqual(ctx.exception.flag, flag)
        self.assertEqual(flag.attempt['repeats'], 4)
        services.review_duplicate_flag(flag, self.admin)
        with self.assertRaises(DuplicateRefund):
            request(self.alice, self.order, [(self.fins.pk, 1)])
        self.assertEqual(DuplicateRefundFlag.objects.count(), 2)

    def test_remaining_quantity_can_still_be_requested(self):
        request(self.alice, self.order, [(self.mask.pk, 1)])
        second = request(self.alice, self.order, [(self.mask.pk, 1)])
        self.assertEqual(second.amount, Decimal('56.00'))
        with self.assertRaises(DuplicateRefund):
            request(self.alice, self.order, [(self.mask.pk, 1)])
        self.assertEqual(Refund.objects.count(), 2)

    def test_cancelled_and_declined_refunds_release_their_items(self):
        r1 = request(self.alice, self.order, [(self.fins.pk, 1)])
        services.cancel(r1, self.alice)
        r2 = request(self.alice, self.order, [(self.fins.pk, 1)])
        services.decline(r2, self.staff, 'Used item', r2.version)
        r3 = request(self.alice, self.order, [(self.fins.pk, 1)])
        self.assertEqual(r3.status, Refund.Status.REQUESTED)
        self.assertFalse(DuplicateRefundFlag.objects.exists())

    def test_more_than_ordered_is_invalid_not_a_duplicate(self):
        with self.assertRaises(InvalidRefund):
            request(self.alice, self.order, [(self.mask.pk, 3)])
        self.assertFalse(Refund.objects.exists())
        self.assertFalse(DuplicateRefundFlag.objects.exists())

    def test_bad_input_is_rejected(self):
        other = make_paid_order(self.alice)
        cases = {
            'no items': dict(items=[]),
            'zero qty': dict(items=[(self.mask.pk, 0)]),
            'negative qty': dict(items=[(self.mask.pk, -1)]),
            'bool qty': dict(items=[(self.mask.pk, True)]),
            'other order line': dict(items=[(other.mask_line.pk, 1)]),
            'unknown line': dict(items=[(999999, 1)]),
            'bad reason': dict(items=[(self.mask.pk, 1)], reason='fraud'),
            'long note': dict(items=[(self.mask.pk, 1)], note='x' * 1001),
            'bad key': dict(items=[(self.mask.pk, 1)], key='not-a-uuid'),
        }
        for name, kw in cases.items():
            with self.subTest(name), self.assertRaises(InvalidRefund):
                request(self.alice, self.order, **kw)
        self.assertFalse(Refund.objects.exists())

    def test_only_shipped_or_delivered_orders_can_be_refunded(self):
        for status in (Order.Status.SHIPPED, Order.Status.DELIVERED):
            with self.subTest(status=status):
                order = make_paid_order(self.alice, status=status)
                self.assertEqual(request(self.alice, order, [(order.fins_line.pk, 1)]).status, 'requested')
        # ruling R7: a confirmed (paid, unshipped) order would still ship refunded goods
        confirmed = make_paid_order(self.alice, status=Order.Status.CONFIRMED)
        with self.assertRaises(InvalidRefund):
            request(self.alice, confirmed, [(confirmed.fins_line.pk, 1)])
        for status in (Order.Status.PENDING_PAYMENT, Order.Status.PAYMENT_FAILED,
                       Order.Status.OUT_OF_STOCK, Order.Status.CANCELLED):
            with self.subTest(status=status):
                order = make_order(account=self.alice, status=status)
                line = OrderItem.objects.create(order=order, product=self.mask.product, quantity=1,
                                                unit_price=Decimal('10.00'), line_total=Decimal('10.00'))
                with self.assertRaises(InvalidRefund):
                    request(self.alice, order, [(line.pk, 1)])

    def test_another_customers_order_raises_not_found(self):
        with self.assertRaises(Order.DoesNotExist):
            request(self.bob, self.order, [(self.mask.pk, 1)])
        self.assertFalse(Refund.objects.exists())

    def test_guest_orders_cannot_be_refunded(self):
        guest = make_order()  # no account
        line = OrderItem.objects.create(order=guest, product=self.mask.product, quantity=1,
                                        unit_price=Decimal('10.00'), line_total=Decimal('10.00'))
        with self.assertRaises(Order.DoesNotExist):
            request(self.alice, guest, [(line.pk, 1)])
        with self.assertRaises(PermissionDenied):
            request(None, guest, [(line.pk, 1)])

    def test_staff_and_admin_cannot_request(self):
        for actor in (self.staff, self.admin):
            with self.subTest(actor=actor.username), self.assertRaises(PermissionDenied):
                request(actor, self.order, [(self.mask.pk, 1)])


class RequestRulesRound1Tests(RefundTestBase):
    def test_repeat_on_fully_refunded_order_is_flagged(self):
        r = self.approved({self.mask.pk: 2, self.fins.pk: 1})
        services.complete(r, self.staff, gateway=self.gw)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.REFUNDED)
        with self.assertRaises(DuplicateRefund):
            request(self.alice, self.order, [(self.fins.pk, 1)])
        flag = DuplicateRefundFlag.objects.get()
        self.assertEqual(flag.matched_refund, r)
        self.assertEqual(Refund.objects.count(), 1)

    def test_return_window_is_30_calendar_days_from_delivery(self):
        day30 = make_paid_order(self.alice, delivered_days_ago=30)
        self.assertEqual(request(self.alice, day30, [(day30.fins_line.pk, 1)]).status, 'requested')
        day31 = make_paid_order(self.alice, delivered_days_ago=31)
        with self.assertRaises(InvalidRefund) as ctx:
            request(self.alice, day31, [(day31.fins_line.pk, 1)])
        self.assertIn('30-day', str(ctx.exception))
        self.assertEqual(services.RETURN_WINDOW_DAYS, 30)

    def test_window_counts_from_shipped_when_not_delivered(self):
        order = make_paid_order(self.alice, status=Order.Status.SHIPPED)
        Order.objects.filter(pk=order.pk).update(delivered_at=None,
                                                 shipped_at=timezone.now() - timedelta(days=31))
        order.refresh_from_db()
        with self.assertRaises(InvalidRefund):
            request(self.alice, order, [(order.fins_line.pk, 1)])

    def test_partial_refunds_sum_to_exact_item_total(self):
        # BC fixture: 1 mask, 1 mask, then fins (last unit gets the tax remainder)
        amounts = [request(self.alice, self.order, [(line.pk, 1)]).amount
                   for line in (self.mask, self.mask, self.fins)]
        self.assertEqual(amounts, [Decimal('56.00'), Decimal('56.00'), Decimal('33.60')])
        self.assertEqual(sum(amounts), Decimal('145.60'))

    def test_rounding_remainder_goes_to_the_last_refund(self):
        # US order (shipping not taxed): 3 x 10.00, tax 1.00 -> shares 0.33, 0.33, then 0.34
        order = make_order(account=self.alice, ship_region='WA', ship_country='US',
                           subtotal=Decimal('30.00'), shipping_cost=Decimal('12.00'),
                           tax_amount=Decimal('1.00'), total_amount=Decimal('43.00'))
        lines = [OrderItem.objects.create(order=order, product=self.mask.product, quantity=1,
                                          unit_price=Decimal('10.00'), line_total=Decimal('10.00'))
                 for _ in range(3)]
        payment = Payment.objects.create(order=order, amount=order.total_amount, method_type='CREDIT_CARD',
                                         token='tok_ok', last4='4242', status='CAPTURED', gateway_ref='fake_x')
        Order.objects.filter(pk=order.pk).update(status='DELIVERED', confirmed_payment=payment,
                                                 delivered_at=timezone.now())
        order.refresh_from_db()
        amounts = [request(self.alice, order, [(line.pk, 1)]).amount for line in lines]
        self.assertEqual(amounts, [Decimal('10.33'), Decimal('10.33'), Decimal('10.34')])
        self.assertEqual(sum(amounts), Decimal('31.00'))

    def test_cancelled_refund_releases_its_tax(self):
        r = request(self.alice, self.order, [(self.mask.pk, 2), (self.fins.pk, 1)])
        services.cancel(r, self.alice)
        again = request(self.alice, self.order, [(self.mask.pk, 2), (self.fins.pk, 1)])
        self.assertEqual(again.amount, Decimal('145.60'))

    def test_mark_shipped_records_shipped_at(self):
        from orders.services import mark_shipped
        order = make_paid_order(self.alice, status=Order.Status.CONFIRMED)
        Order.objects.filter(pk=order.pk).update(shipped_at=None, delivered_at=None)
        shipped = mark_shipped(self.staff, order.pk, None, 'TRACK1')
        self.assertIsNotNone(shipped.shipped_at)


class RiskScoreTests(RefundTestBase):
    def codes(self, refund):
        return {f['code']: f['points'] for f in refund.risk_factors}

    def test_first_small_recent_request_is_low_risk(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        self.assertEqual((r.risk_score, r.risk_level, r.risk_factors), (0, 'low', []))

    def test_factors_add_up_and_are_explained(self):
        for _ in range(3):
            past = make_paid_order(self.alice)
            request(self.alice, past, [(past.fins_line.pk, 1)])
        with self.assertRaises(DuplicateRefund):
            request(self.alice, past, [(past.fins_line.pk, 1)])
        old = make_paid_order(self.alice, created_days_ago=75)
        r = request(self.alice, old, {old.mask_line.pk: 2, old.fins_line.pk: 1})
        codes = self.codes(r)
        self.assertEqual(codes, {'prior_refunds': 35, 'order_age': 20, 'amount_share': 20,
                                 'duplicate_attempts': 25})
        self.assertEqual(r.risk_score, 100)
        self.assertEqual(r.risk_level, 'high')
        for f in r.risk_factors:
            self.assertTrue(f['label'])

    def test_medium_band(self):
        old = make_paid_order(self.alice, created_days_ago=45)
        r = request(self.alice, old, {old.mask_line.pk: 2, old.fins_line.pk: 1})
        self.assertEqual(self.codes(r), {'order_age': 10, 'amount_share': 20})
        self.assertEqual((r.risk_score, r.risk_level), (30, 'med'))

    def test_customer_view_never_contains_risk(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        view = services.customer_refund_view(r)
        self.assertEqual(set(view), set(CUSTOMER_FIELDS))
        self.assertFalse([k for k in view if 'risk' in k or 'decided_by' in k])
        self.assertEqual(view['reference'], r.reference)
        self.assertEqual(view['status_label'], 'Requested')
        self.assertNotIn(str(r.risk_score) + ' ', str(view))


class TransitionTests(RefundTestBase):
    def test_approve_records_decision_and_bumps_version(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        r = services.approve(r, self.staff, 1)
        r.refresh_from_db()
        self.assertEqual((r.status, r.version, r.decided_by), ('approved', 2, self.staff))
        self.assertIsNotNone(r.decided_at)
        self.assertEqual(self.events(r)[-1], ('approved', 'requested', 'approved'))

    def test_stale_version_is_rejected_without_change(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        services.approve(r, self.staff, 1)
        with self.assertRaises(StaleRefund) as ctx:
            services.decline(r, self.admin, 'No', 1)
        self.assertEqual(ctx.exception.current_version, 2)
        r.refresh_from_db()
        self.assertEqual(r.status, 'approved')
        self.assertEqual(len(self.events(r)), 2)

    def test_customers_cannot_decide(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        for call in (lambda: services.approve(r, self.alice, 1),
                     lambda: services.decline(r, self.alice, 'x', 1),
                     lambda: services.undo_approval(r, self.alice, 1),
                     lambda: services.complete(r, self.alice, gateway=self.gw)):
            with self.assertRaises(PermissionDenied):
                call()
        with self.assertRaises(PermissionDenied):
            services.approve(r, None, 1)

    def test_approve_only_from_requested(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        r = services.decline(r, self.staff, 'Opened and used', 1)
        with self.assertRaises(InvalidTransition):
            services.approve(r, self.staff, r.version)

    def test_undo_only_from_approved(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        with self.assertRaises(InvalidTransition):
            services.undo_approval(r, self.staff, 1)
        r = services.approve(r, self.staff, 1)
        r = services.undo_approval(r, self.admin, r.version)
        r.refresh_from_db()
        self.assertEqual((r.status, r.version, r.decided_by, r.decided_at), ('requested', 3, None, None))
        self.assertEqual(self.events(r)[-1], ('approval_undone', 'approved', 'requested'))
        r = services.approve(r, self.approver, r.version)
        r = services.complete(r, self.staff, gateway=self.gw)
        with self.assertRaises(InvalidTransition):
            services.undo_approval(r, self.staff, r.version)

    def test_decline_needs_a_reason(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        with self.assertRaises(InvalidRefund):
            services.decline(r, self.staff, '   ', 1)
        r = services.decline(r, self.staff, ' Item was used ', 1)
        r.refresh_from_db()
        self.assertEqual((r.status, r.decline_reason, r.decided_by), ('declined', 'Item was used', self.staff))
        self.assertEqual(self.events(r)[-1], ('declined', 'requested', 'declined'))

    def test_customer_cancels_own_requested_refund_only(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        with self.assertRaises(Refund.DoesNotExist):
            services.cancel(r, self.bob)
        with self.assertRaises(PermissionDenied):
            services.cancel(r, self.staff)
        r = services.cancel(r, self.alice)
        self.assertEqual(r.status, 'cancelled')
        self.assertEqual(self.events(r)[-1], ('cancelled', 'requested', 'cancelled'))
        approved = self.approved()
        with self.assertRaises(InvalidTransition):
            services.cancel(approved, self.alice)


class CompleteTests(RefundTestBase):
    def refund_calls(self, gw=None):
        return [c for c in (gw or self.gw).calls if c[0] == 'refund']

    def test_complete_refunds_once_restocks_and_records(self):
        r = self.approved([(self.mask.pk, 2)])
        r = services.complete(r, self.staff, gateway=self.gw)
        r.refresh_from_db()
        self.assertEqual(r.status, 'refunded')
        self.assertIsNotNone(r.refunded_at)
        self.assertTrue(r.gateway_ref.startswith('re_'))
        self.assertEqual(self.refund_calls(), [('refund', f'refund-{r.idempotency_key}')])
        payment = Payment.objects.get(pk=r.payment_id)
        self.assertEqual(payment.refunded_amount, r.amount)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)  # partial refund
        self.mask.product.refresh_from_db()
        self.assertEqual(self.mask.product.stock_quantity, 5)
        mv = InventoryMovement.objects.get(reason=InventoryMovement.Reason.REFUND)
        self.assertEqual((mv.product_id, mv.change_qty, mv.reference_order_id),
                         (self.mask.product_id, 2, self.order.pk))
        self.assertEqual(self.events(r)[-1], ('refunded', 'approved', 'refunded'))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.DELIVERED)

    def test_second_complete_does_not_call_gateway_again(self):
        r = self.approved()
        services.complete(r, self.staff, gateway=self.gw)
        again = services.complete(r, self.staff, gateway=self.gw)
        self.assertEqual(again.status, 'refunded')
        self.assertEqual(len(self.refund_calls()), 1)
        self.assertEqual(InventoryMovement.objects.filter(reason='REFUND').count(), 1)
        self.assertEqual(RefundEvent.objects.filter(refund=r, action='refunded').count(), 1)

    def test_approver_cannot_issue_their_own_approval(self):
        # M4: separation of duties; nothing is sent and the refund stays approved
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        r = services.approve(r, self.staff, r.version)
        with self.assertRaisesMessage(InvalidTransition, 'a second person must issue it'):
            services.complete(r, self.staff, gateway=self.gw)
        r.refresh_from_db()
        self.assertEqual(r.status, 'approved')
        self.assertIsNone(r.payout_attempted_at)
        self.assertEqual(self.refund_calls(), [])

    def test_another_staff_member_can_issue(self):
        r = self.approved()
        other = make_account('kim', ROLE_STAFF)
        self.assertEqual(services.complete(r, other, gateway=self.gw).status, 'refunded')

    def test_admin_may_issue_their_own_approval(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        r = services.approve(r, self.admin, r.version)
        self.assertEqual(services.complete(r, self.admin, gateway=self.gw).status, 'refunded')

    def test_complete_requires_approval(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        with self.assertRaises(InvalidTransition):
            services.complete(r, self.staff, gateway=self.gw)
        self.assertEqual(self.refund_calls(), [])

    def test_full_refund_marks_order_and_payment_refunded(self):
        r = self.approved({self.mask.pk: 2, self.fins.pk: 1})
        services.complete(r, self.admin, gateway=self.gw)
        self.order.refresh_from_db()
        payment = Payment.objects.get(pk=r.payment_id)
        self.assertEqual(self.order.status, Order.Status.REFUNDED)
        # items + tax are refunded; shipping (12.00) is kept
        self.assertEqual(payment.refunded_amount, Decimal('145.60'))
        self.assertEqual(payment.status, Payment.Status.CAPTURED)

    def assert_nothing_paid(self, r):
        r.refresh_from_db()
        self.assertEqual(r.status, 'approved')
        self.assertEqual(Payment.objects.get(pk=r.payment_id).refunded_amount, Decimal('0.00'))
        self.mask.product.refresh_from_db()
        self.assertEqual(self.mask.product.stock_quantity, 3)
        self.assertFalse(InventoryMovement.objects.filter(reason='REFUND').exists())
        self.assertFalse(RefundEvent.objects.filter(refund=r, action='refunded').exists())
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.DELIVERED)

    def test_gateway_decline_moves_refund_to_payout_declined(self):
        r = self.approved()
        with self.assertRaises(RefundGatewayError) as ctx:
            services.complete(r, self.staff, gateway=DeclinesFirstAttempt())
        self.assertEqual(str(ctx.exception), services.PAYOUT_DECLINED_MESSAGE)
        r.refresh_from_db()
        self.assertEqual((r.status, r.version, r.payout_attempt), ('payout_declined', 3, 1))
        self.assertIsNone(r.payout_attempted_at)  # the provider said no: nothing moved
        self.assertEqual(self.events(r)[-1], ('payout_declined', 'approved', 'payout_declined'))
        self.assertIn('card_declined', RefundEvent.objects.filter(refund=r).last().note)
        self.assertEqual(Payment.objects.get(pk=r.payment_id).refunded_amount, Decimal('0.00'))
        self.assertFalse(InventoryMovement.objects.filter(reason='REFUND').exists())
        # staff can't retry, undo or decline it; only an admin resolves it
        for call in (lambda: services.complete(r, self.staff, gateway=self.gw),
                     lambda: services.undo_approval(r, self.staff, r.version),
                     lambda: services.decline(r, self.staff, 'No', r.version)):
            with self.assertRaises(InvalidTransition):
                call()
        with self.assertRaises(InvalidTransition):
            services.cancel(r, self.alice)

    def test_gateway_timeout_keeps_payout_marker_and_blocks_changes(self):
        class TimesOut(FakeGateway):
            def refund(self, payment, amount, idempotency_key):
                self._record('refund', idempotency_key)
                raise GatewayTimeout('refund timed out')

        r = self.approved()
        with self.assertRaises(RefundGatewayError) as ctx:
            services.complete(r, self.staff, gateway=TimesOut())
        self.assertEqual(str(ctx.exception), 'The refund may have been sent; retry to confirm.')
        self.assert_nothing_paid(r)
        self.assertIsNotNone(r.payout_attempted_at)
        for call in (lambda: services.undo_approval(r, self.staff, r.version),
                     lambda: services.decline(r, self.staff, 'No', r.version)):
            with self.assertRaises(services.PayoutPending):
                call()
        r.refresh_from_db()
        self.assertEqual((r.status, r.version), ('approved', 2))
        # retrying complete uses the same gateway key and finishes the refund
        r = services.complete(r, self.staff, gateway=self.gw)
        self.assertEqual(r.status, 'refunded')
        self.assertEqual(self.refund_calls(), [('refund', f'refund-{r.idempotency_key}')])

    def test_customer_cannot_cancel_after_payout_attempt(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        # a requested refund with a payout marker cannot exist through the services; force it
        Refund.objects.filter(pk=r.pk).update(payout_attempted_at=timezone.now())
        with self.assertRaises(services.PayoutPending):
            services.cancel(r, self.alice)

    def test_damaged_items_are_written_off_not_restocked(self):
        for reason in ('damaged', 'not_as_described'):
            with self.subTest(reason=reason):
                order = make_paid_order(self.alice)
                r = request(self.alice, order, [(order.mask_line.pk, 2)], reason=reason)
                r = services.approve(r, self.approver, r.version)
                r = services.complete(r, self.staff, gateway=self.gw)
                self.assertEqual(r.status, 'refunded')
                product = Product.objects.get(pk=order.mask_line.product_id)
                self.assertEqual(product.stock_quantity, 3)
                self.assertFalse(InventoryMovement.objects.filter(reference_order=order).exists())
                event = RefundEvent.objects.get(refund=r, action='refunded')
                self.assertEqual(event.note, 'Written off, not restocked: 2 x Mask')

    def test_other_reasons_restock_with_movement(self):
        r = self.approved([(self.mask.pk, 1)])  # wrong_size
        services.complete(r, self.staff, gateway=self.gw)
        self.mask.product.refresh_from_db()
        self.assertEqual(self.mask.product.stock_quantity, 4)
        self.assertEqual(InventoryMovement.objects.get(reference_order=self.order).change_qty, 1)
        self.assertEqual(RefundEvent.objects.get(refund=r, action='refunded').note, '')


class DeclinesFirstAttempt(FakeGateway):
    """Definitely declines the first payout attempt key (refund-<key>), behaves normally after."""
    def refund(self, payment, amount, idempotency_key):
        if not re.search(r'-a\d+$', idempotency_key):
            self._record('refund', idempotency_key)
            return GatewayResult(ok=False, ref='', error='card_declined')
        return super().refund(payment, amount, idempotency_key)


class DeclinedPayoutTests(RefundTestBase):
    def declined(self, items=None):
        r = self.approved(items)
        with self.assertRaises(RefundGatewayError):
            services.complete(r, self.staff, gateway=DeclinesFirstAttempt())
        r.refresh_from_db()
        return r

    def test_decline_then_successful_retry_moves_money_once(self):
        r = self.declined()
        gw = DeclinesFirstAttempt()
        done = services.retry_payout(r, self.admin, r.version, gateway=gw)
        self.assertEqual((done.status, done.payout_attempt), ('refunded', 2))
        key = f'refund-{r.idempotency_key}'
        self.assertEqual(gw.calls, [('refund', f'{key}-a2')])
        self.assertTrue(done.gateway_ref.startswith('re_'))
        # the provider moved money once, for the successful attempt only
        self.assertEqual(FakeGateway._refunded[r.payment.gateway_ref], r.amount)
        self.assertNotIn(key, FakeGateway._refunds)
        payment = Payment.objects.get(pk=r.payment_id)
        self.assertEqual(payment.refunded_amount, r.amount)
        self.assertEqual(InventoryMovement.objects.filter(reason='REFUND').count(), 1)
        self.assertEqual([e[0] for e in self.events(r)],
                         ['requested', 'approved', 'payout_declined', 'payout_retried', 'refunded'])
        # a repeat of the same retry (double submit, stale page) does nothing more
        with self.assertRaises(StaleRefund):
            services.retry_payout(r, self.admin, r.version, gateway=gw)
        self.assertEqual(len(gw.calls), 1)

    def test_retry_declined_again_uses_a_new_attempt_each_time(self):
        class AlwaysDeclines(FakeGateway):
            def refund(self, payment, amount, idempotency_key):
                self._record('refund', idempotency_key)
                return GatewayResult(ok=False, ref='', error='card_declined')

        r = self.declined()
        gw = AlwaysDeclines()
        with self.assertRaises(RefundGatewayError):
            services.retry_payout(r, self.admin, r.version, gateway=gw)
        r.refresh_from_db()
        self.assertEqual((r.status, r.payout_attempt), ('payout_declined', 2))
        done = services.retry_payout(r, self.admin, r.version, gateway=self.gw)
        self.assertEqual((done.status, done.payout_attempt), ('refunded', 3))
        self.assertEqual([c[1] for c in gw.calls + self.gw.calls],
                         [f'refund-{r.idempotency_key}-a2', f'refund-{r.idempotency_key}-a3'])

    def test_retry_that_times_out_is_completed_with_the_same_attempt_key(self):
        class TimesOut(FakeGateway):
            def refund(self, payment, amount, idempotency_key):
                self._record('refund', idempotency_key)
                raise GatewayTimeout('refund timed out')

        r = self.declined()
        with self.assertRaises(RefundGatewayError):
            services.retry_payout(r, self.admin, r.version, gateway=TimesOut())
        r.refresh_from_db()
        self.assertEqual((r.status, r.payout_attempt), ('approved', 2))
        self.assertIsNotNone(r.payout_attempted_at)
        done = services.complete(r, self.staff, gateway=self.gw)
        self.assertEqual(done.status, 'refunded')
        self.assertEqual(self.gw.calls, [('refund', f'refund-{r.idempotency_key}-a2')])

    def test_retry_marks_the_payout_in_the_attempt_commit_even_if_complete_stops_early(self):
        r = self.declined()
        self.assertIsNone(r.payout_attempted_at)
        with patch.object(services, 'complete', side_effect=RuntimeError('stopped early')):
            with self.assertRaises(RuntimeError):
                services.retry_payout(r, self.admin, r.version, gateway=self.gw)
        r.refresh_from_db()
        self.assertEqual((r.status, r.payout_attempt), ('approved', 2))
        # not a plain approved refund: staff cannot undo or treat it as fresh
        self.assertIsNotNone(r.payout_attempted_at)
        with self.assertRaises(PayoutPending):
            services.undo_approval(r, self.staff, r.version)

    def overfill_payment(self, r, leave=Decimal('0.01')):
        """Another refund on the same payment completed in between: less is left than r needs."""
        payment = Payment.objects.get(pk=r.payment_id)
        Payment.objects.filter(pk=payment.pk).update(refunded_amount=payment.amount - leave)

    def test_retry_that_overflows_the_payment_is_not_left_stuck(self):
        # A-I1: the attempt marker is committed by retry_payout; complete() then stops before the
        # gateway (payment overflow). The unsent attempt must not leave the refund "pending payout"
        # forever: the marker is cleared, so staff can undo the approval and decline it.
        r = self.declined()
        self.overfill_payment(r)
        gw = FakeGateway()
        with self.assertRaisesMessage(InvalidTransition, 'more than is left on the payment'):
            services.retry_payout(r, self.admin, r.version, gateway=gw)
        r.refresh_from_db()
        self.assertEqual((r.status, r.payout_attempt), ('approved', 2))
        self.assertIsNone(r.payout_attempted_at)
        self.assertEqual([c for c in gw.calls if c[0] == 'refund'], [])
        r = services.undo_approval(r, self.staff, r.version)
        r = services.decline(r, self.staff, 'Already refunded on this payment', r.version)
        self.assertEqual(r.status, 'declined')

    def test_overflow_race_after_the_marker_clears_the_unsent_attempt(self):
        # plain complete(): the payout marker is committed in step 1, then another refund fills
        # the payment before step 2 locks it. The gateway was never called, so the marker goes.
        r = self.approved()
        real = services._lock_payment_for

        def race(refund):
            self.overfill_payment(refund)
            return real(refund)
        with patch.object(services, '_lock_payment_for', side_effect=race):
            with self.assertRaises(InvalidTransition):
                services.complete(r, self.staff, gateway=self.gw)
        r.refresh_from_db()
        self.assertEqual(r.status, 'approved')
        self.assertIsNone(r.payout_attempted_at)
        self.assertEqual([c for c in self.gw.calls if c[0] == 'refund'], [])
        services.undo_approval(r, self.staff, r.version)

    def test_an_attempt_that_may_have_reached_the_gateway_keeps_its_marker(self):
        # a timeout earlier set the marker under this key: a later pre-gateway failure must not
        # clear it (the first call may have paid; only completing with the same key is safe)
        class TimesOut(FakeGateway):
            def refund(self, payment, amount, idempotency_key):
                raise GatewayTimeout('refund timed out')
        r = self.approved()
        with self.assertRaises(RefundGatewayError):
            services.complete(r, self.staff, gateway=TimesOut())
        r.refresh_from_db()
        marker = r.payout_attempted_at
        self.overfill_payment(r)
        with self.assertRaises(InvalidTransition):
            services.complete(r, self.staff, gateway=self.gw)
        r.refresh_from_db()
        self.assertEqual(r.payout_attempted_at, marker)

    def test_admin_records_a_refund_made_outside_aria(self):
        r = self.declined({self.mask.pk: 2, self.fins.pk: 1})
        with self.assertRaises(InvalidRefund):
            services.mark_refunded_outside(r, self.admin, '  ', r.version)
        done = services.mark_refunded_outside(r, self.admin, 'E-transfer sent by finance, ref 4471', r.version)
        self.assertEqual((done.status, done.refunded_outside, done.gateway_ref), ('refunded', True, None))
        self.assertIsNotNone(done.refunded_at)
        event = RefundEvent.objects.filter(refund=r).last()
        self.assertEqual((event.action, event.from_status, event.to_status, event.actor_id),
                         ('refunded_outside', 'payout_declined', 'refunded', self.admin.pk))
        self.assertIn('E-transfer sent by finance', event.note)
        payment = Payment.objects.get(pk=r.payment_id)
        self.assertEqual(payment.refunded_amount, Decimal('145.60'))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.REFUNDED)
        self.mask.product.refresh_from_db()
        self.assertEqual(self.mask.product.stock_quantity, 5)
        self.assertNotIn(f'refund-{r.idempotency_key}-a2', FakeGateway._refunds)
        with self.assertRaises(StaleRefund):
            services.mark_refunded_outside(r, self.admin, 'again', r.version)

    def test_only_admins_resolve_and_only_declined_payouts(self):
        r = self.declined()
        with self.assertRaises(PermissionDenied):
            services.retry_payout(r, self.staff, r.version, gateway=self.gw)
        with self.assertRaises(PermissionDenied):
            services.mark_refunded_outside(r, self.staff, 'note', r.version)
        approved = self.approved([(self.fins.pk, 1)])
        with self.assertRaises(InvalidTransition):
            services.retry_payout(approved, self.admin, approved.version, gateway=self.gw)
        with self.assertRaises(InvalidTransition):
            services.mark_refunded_outside(approved, self.admin, 'note', approved.version)
        self.assertEqual(self.gw.calls, [])

    def test_declined_payout_keeps_its_items_reserved(self):
        r = self.declined([(self.mask.pk, 2)])
        with self.assertRaises(DuplicateRefund):
            request(self.alice, self.order, [(self.mask.pk, 1)])
        self.assertEqual(services.customer_refund_view(r)['status'], 'approved')

    def test_payout_key_per_attempt(self):
        r = Refund(idempotency_key=uuid.UUID(int=1))
        self.assertEqual(services.payout_key(r), f'refund-{r.idempotency_key}')
        r.payout_attempt = 4
        self.assertEqual(services.payout_key(r), f'refund-{r.idempotency_key}-a4')


class RefundModelTests(RefundTestBase):
    def test_events_are_append_only(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        event = RefundEvent.objects.get(refund=r)
        event.note = 'edited'
        with self.assertRaises(AppendOnlyError):
            event.save()
        with self.assertRaises(AppendOnlyError):
            event.delete()

    def test_database_rejects_update_and_delete_of_events(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        event = RefundEvent.objects.get(refund=r)
        for attempt in (lambda: RefundEvent.objects.filter(pk=event.pk).update(note='edited'),
                        lambda: RefundEvent.objects.filter(pk=event.pk).delete()):
            with self.subTest(), self.assertRaises(IntegrityError), transaction.atomic():
                attempt()
        for sql in ('UPDATE refund_events SET to_status = %s WHERE event_id = %s',
                    'DELETE FROM refund_events WHERE event_id = %s AND to_status <> %s'):
            params = ['refunded', event.pk] if sql.startswith('UPDATE') else [event.pk, 'x']
            with self.subTest(sql=sql), self.assertRaises(IntegrityError), transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(sql, params)
        event.refresh_from_db()
        self.assertEqual((event.to_status, event.note), ('requested', ''))

    def test_db_rejects_duplicate_idempotency_key_and_bad_states(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        with self.assertRaises(IntegrityError), transaction.atomic():
            Refund.objects.create(order=self.order, account=self.alice, payment=r.payment,
                                  amount=Decimal('1.00'), reason='other', idempotency_key=r.idempotency_key)
        for update in ({'status': 'declined'},          # no decline reason, no decider
                       {'status': 'approved'},          # no decider
                       {'risk_score': 101},
                       {'amount': Decimal('0.00')},
                       {'reason': 'fraud'}):
            with self.subTest(update=update), self.assertRaises(IntegrityError), transaction.atomic():
                Refund.objects.filter(pk=r.pk).update(**update)

    def test_db_rejects_payment_refunds_above_amount(self):
        payment = self.order.confirmed_payment
        with self.assertRaises(IntegrityError), transaction.atomic():
            Payment.objects.filter(pk=payment.pk).update(refunded_amount=payment.amount + 1)

    def test_order_reference(self):
        self.assertEqual(self.order.reference, f'AR-{self.order.pk:06d}')
        self.assertEqual(Order(order_id=7306).reference, 'AR-007306')
        self.assertEqual(Refund(refund_id=42).reference, 'RF-000042')
