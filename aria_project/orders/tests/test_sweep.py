"""Pending-payment sweep (orders/sweep.py, manage.py sweep_pending_payments) and order events."""
import uuid
from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.utils import timezone

from accounts.models import Account
from orders.models import AppendOnlyError, Order, OrderEvent
from orders.sweep import sweep_pending_payments
from orders.tests.test_models import make_order
from payments.gateway import FakeGateway, GatewayResult
from payments.models import Payment

HOUR = timedelta(hours=1)


class VoidRefused(FakeGateway):
    def void(self, ref):
        self._record('void', ref)
        return GatewayResult(ok=False, ref=ref, error='processing_error')


def pending_order(account, age=timedelta(hours=2), ref='auto', status=Order.Status.PENDING_PAYMENT):
    order = make_order(account=account, total_amount=Decimal('50.00'))
    payment = None
    if ref is not None:
        payment = Payment.objects.create(
            order=order, amount=Decimal('50.00'), method_type='CREDIT_CARD', token='tok_ok', last4='4242',
            status=Payment.Status.AUTHORIZED,
            gateway_ref=f'fake_tok_ok_{uuid.uuid4().hex}' if ref == 'auto' else ref)
    confirmed = payment if status in ('CONFIRMED', 'SHIPPED') else None
    Order.objects.filter(pk=order.pk).update(status=status, created_at=timezone.now() - age,
                                             confirmed_payment=confirmed)
    order.refresh_from_db()
    return order, payment


class SweepTests(TestCase):
    def setUp(self):
        self.alice = Account.objects.create(username='alice', password_hash='x')
        self.gw = FakeGateway()

    def sweep(self, older_than=timedelta(minutes=30), gw=None):
        return sweep_pending_payments(older_than, gateway=gw or self.gw)

    def test_stuck_order_is_voided_failed_and_recorded(self):
        order, payment = pending_order(self.alice)
        result = self.sweep()
        self.assertEqual(result.closed, [order.pk])
        order.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PAYMENT_FAILED)
        self.assertIsNone(order.confirmed_payment)
        self.assertEqual(payment.status, Payment.Status.VOIDED)
        self.assertEqual(self.gw.calls, [('void', payment.gateway_ref)])
        event = OrderEvent.objects.get(order=order)
        self.assertEqual((event.action, event.from_status, event.to_status, event.actor),
                         ('payment_swept', 'PENDING_PAYMENT', 'PAYMENT_FAILED', None))
        self.assertIn('authorization released', event.note)

    def test_sweep_is_idempotent(self):
        order, payment = pending_order(self.alice)
        self.sweep()
        again = self.sweep()
        self.assertEqual(again.closed, [])
        self.assertEqual(len(self.gw.calls), 1)
        self.assertEqual(OrderEvent.objects.filter(order=order).count(), 1)

    def test_confirmed_and_other_orders_are_never_touched(self):
        for status in ('CONFIRMED', 'SHIPPED', 'PAYMENT_FAILED', 'OUT_OF_STOCK'):
            pending_order(self.alice, status=status)
        before = list(Order.objects.order_by('pk').values_list('status', flat=True))
        self.assertEqual(self.sweep().closed, [])
        self.assertEqual(list(Order.objects.order_by('pk').values_list('status', flat=True)), before)
        self.assertEqual(self.gw.calls, [])
        self.assertFalse(OrderEvent.objects.exists())
        self.assertEqual(set(Payment.objects.values_list('status', flat=True)), {'AUTHORIZED'})

    def test_recent_pending_orders_are_left_alone(self):
        recent, _ = pending_order(self.alice, age=timedelta(minutes=10))
        old, _ = pending_order(self.alice, age=HOUR)
        self.assertEqual(self.sweep().closed, [old.pk])
        recent.refresh_from_db()
        self.assertEqual(recent.status, Order.Status.PENDING_PAYMENT)

    def test_failed_void_is_recorded_for_follow_up(self):
        order, payment = pending_order(self.alice)
        result = self.sweep(gw=VoidRefused())
        self.assertEqual((result.voided, result.void_failed), (0, 1))
        payment.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.VOID_FAILED)
        self.assertEqual(order.status, Order.Status.PAYMENT_FAILED)

    def test_no_authorization_found_still_closes_the_order(self):
        order, _ = pending_order(self.alice, ref=None)
        _, no_ref = pending_order(self.alice, ref='')
        self.assertEqual(len(self.sweep().closed), 2)
        order.refresh_from_db()
        no_ref.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PAYMENT_FAILED)
        self.assertEqual(no_ref.status, Payment.Status.FAILED)
        self.assertEqual(self.gw.calls, [])

    def test_too_short_cutoff_is_refused(self):
        with self.assertRaises(ValueError):
            self.sweep(older_than=timedelta(minutes=1))


class SweepCommandTests(TestCase):
    def setUp(self):
        self.alice = Account.objects.create(username='alice', password_hash='x')

    def test_command_sweeps_with_older_than(self):
        order, _ = pending_order(self.alice, age=timedelta(minutes=45))
        out = StringIO()
        call_command('sweep_pending_payments', '--older-than', '30m', stdout=out)
        self.assertIn('Closed 1 order(s)', out.getvalue())
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PAYMENT_FAILED)

    def test_dry_run_changes_nothing(self):
        order, _ = pending_order(self.alice)
        out = StringIO()
        call_command('sweep_pending_payments', '--older-than', '1h', '--dry-run', stdout=out)
        self.assertIn(order.reference, out.getvalue())
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PENDING_PAYMENT)

    def test_bad_or_short_ages_are_rejected(self):
        for value in ('30', 'soon', '2m', '-5m'):
            with self.subTest(value=value), self.assertRaises(CommandError):
                call_command('sweep_pending_payments', '--older-than', value, stdout=StringIO())


class OrderEventAppendOnlyTests(TestCase):
    def setUp(self):
        alice = Account.objects.create(username='alice', password_hash='x')
        order, _ = pending_order(alice)
        sweep_pending_payments(timedelta(minutes=30), gateway=FakeGateway())
        self.event = OrderEvent.objects.get(order=order)

    def test_model_refuses_changes(self):
        self.event.note = 'edited'
        with self.assertRaises(AppendOnlyError):
            self.event.save()
        with self.assertRaises(AppendOnlyError):
            self.event.delete()

    def test_database_rejects_update_and_delete(self):
        for attempt in (lambda: OrderEvent.objects.filter(pk=self.event.pk).update(note='edited'),
                        lambda: OrderEvent.objects.filter(pk=self.event.pk).delete()):
            with self.subTest(), self.assertRaises(IntegrityError), transaction.atomic():
                attempt()
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as c:
            c.execute('UPDATE order_events SET note = %s WHERE event_id = %s', ['x', self.event.pk])
        self.event.refresh_from_db()
        self.assertNotEqual(self.event.note, 'edited')
