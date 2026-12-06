"""Refund domain services (CLAUDE.md invariant 3) and model rules."""
import uuid
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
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
    DuplicateRefund, InvalidRefund, InvalidTransition, RefundGatewayError, StaleRefund,
)


def make_account(username, role=ROLE_CUSTOMER):
    return Account.objects.create(username=username, password_hash='x', account_type=role)


# confirmed BC order: 2 x mask @ 50.00 + 1 x fins @ 30.00, shipping 12.00, 12% tax on 142.00
def make_paid_order(account, status=Order.Status.DELIVERED, created_days_ago=0):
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
    Order.objects.filter(pk=order.pk).update(status=status, confirmed_payment=payment, created_at=created)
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
        self.admin = make_account('ada', ROLE_ADMIN)
        self.order = make_paid_order(self.alice)
        self.mask = self.order.mask_line
        self.fins = self.order.fins_line
        self.gw = FakeGateway()

    def approved(self, items=None):
        r = request(self.alice, self.order, items or [(self.mask.pk, 1)])
        return services.approve(r, self.staff, r.version)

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
        # 50.00 + its share of tax 17.04 * 50/130 = 6.5538 -> 6.55; shipping is not refunded
        self.assertEqual(r.amount, Decimal('56.55'))
        [item] = r.items.all()
        self.assertEqual((item.order_item, item.quantity, item.amount), (self.mask, 1, Decimal('56.55')))
        self.assertEqual(r.reference, f'RF-{r.pk:06d}')
        self.assertTrue(r.was_created)
        self.assertEqual(self.events(r), [('requested', '', 'requested')])
        self.assertEqual(RefundEvent.objects.get(refund=r).actor, self.alice)

    def test_items_may_be_a_mapping_and_repeat_lines_are_summed(self):
        r = request(self.alice, self.order, {self.mask.pk: 2, self.fins.pk: 1})
        # 130.00 + all of the 17.04 tax
        self.assertEqual(r.amount, Decimal('147.04'))
        self.assertEqual(RefundItem.objects.filter(refund=r).count(), 2)

    def test_repeated_lines_are_summed(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1), (self.mask.pk, 1)])
        [item] = r.items.all()
        self.assertEqual(item.quantity, 2)
        self.assertEqual(r.amount, Decimal('113.11'))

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
        self.assertEqual(DuplicateRefundFlag.objects.filter(matched_refund=r).count(), 2)

    def test_remaining_quantity_can_still_be_requested(self):
        request(self.alice, self.order, [(self.mask.pk, 1)])
        second = request(self.alice, self.order, [(self.mask.pk, 1)])
        self.assertEqual(second.amount, Decimal('56.55'))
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

    def test_only_paid_orders_can_be_refunded(self):
        for status in (Order.Status.CONFIRMED, Order.Status.SHIPPED, Order.Status.DELIVERED):
            with self.subTest(status=status):
                order = make_paid_order(self.alice, status=status)
                self.assertEqual(request(self.alice, order, [(order.fins_line.pk, 1)]).status, 'requested')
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
        r = services.approve(r, self.staff, r.version)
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
        self.assertEqual(payment.refunded_amount, Decimal('147.04'))
        self.assertEqual(payment.status, Payment.Status.CAPTURED)

    def test_gateway_failure_rolls_back_everything(self):
        class Declines(FakeGateway):
            def refund(self, payment, amount, idempotency_key):
                self._record('refund', idempotency_key)
                return GatewayResult(ok=False, ref='', error='processing_error')

        class TimesOut(FakeGateway):
            def refund(self, payment, amount, idempotency_key):
                self._record('refund', idempotency_key)
                raise GatewayTimeout('refund timed out')

        r = self.approved()
        for gw in (Declines(), TimesOut()):
            with self.subTest(gw=type(gw).__name__), self.assertRaises(RefundGatewayError):
                services.complete(r, self.staff, gateway=gw)
            r.refresh_from_db()
            self.assertEqual(r.status, 'approved')
            self.assertEqual(Payment.objects.get(pk=r.payment_id).refunded_amount, Decimal('0.00'))
            self.mask.product.refresh_from_db()
            self.assertEqual(self.mask.product.stock_quantity, 3)
            self.assertFalse(InventoryMovement.objects.filter(reason='REFUND').exists())
            self.assertFalse(RefundEvent.objects.filter(refund=r, action='refunded').exists())
        # retrying with the same refund reuses the same gateway key
        services.complete(r, self.staff, gateway=self.gw)
        self.assertEqual(self.refund_calls(), [('refund', f'refund-{r.idempotency_key}')])


class RefundModelTests(RefundTestBase):
    def test_events_are_append_only(self):
        r = request(self.alice, self.order, [(self.mask.pk, 1)])
        event = RefundEvent.objects.get(refund=r)
        event.note = 'edited'
        with self.assertRaises(AppendOnlyError):
            event.save()
        with self.assertRaises(AppendOnlyError):
            event.delete()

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
