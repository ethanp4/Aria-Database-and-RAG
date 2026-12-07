"""Admin payment follow-ups (payments/views.py), retry void, and the declined-payout actions on
the refund page (refunds/staff_views.py)."""
import uuid
from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import ROLE_ADMIN, ROLE_STAFF
from orders.models import Order, OrderEvent
from payments import services
from payments.gateway import FakeGateway, GatewayResult
from payments.models import Payment
from refunds import services as refund_services
from refunds.models import Refund
from refunds.services import RefundGatewayError
from refunds.test_console import login
from refunds.test_services import DeclinesFirstAttempt, make_account, make_paid_order, request


class VoidRefused(FakeGateway):
    def void(self, ref):
        self._record('void', ref)
        return GatewayResult(ok=False, ref=ref, error='processing_error')


class FollowupBase(TestCase):
    def setUp(self):
        self.alice = make_account('alice')
        self.staff = make_account('sam', ROLE_STAFF)
        self.approver = make_account('max', ROLE_STAFF)
        self.admin = make_account('ada', ROLE_ADMIN)
        self.order = make_paid_order(self.alice)

    def declined_refund(self):
        r = request(self.alice, self.order, [(self.order.mask_line.pk, 1)])
        r = refund_services.approve(r, self.approver, r.version)
        with self.assertRaises(RefundGatewayError):
            refund_services.complete(r, self.staff, gateway=DeclinesFirstAttempt())
        r.refresh_from_db()
        return r

    def void_failed_payment(self):
        order = make_paid_order(self.alice)
        Order.objects.filter(pk=order.pk).update(status=Order.Status.OUT_OF_STOCK, confirmed_payment=None)
        return Payment.objects.create(order=order, amount=order.total_amount, method_type='CREDIT_CARD',
                                      token='tok_ok', last4='4242', card_brand='Visa',
                                      status=Payment.Status.VOID_FAILED,
                                      gateway_ref=f'fake_tok_ok_{uuid.uuid4().hex}')


class RetryVoidTests(FollowupBase):
    def test_released_only_when_the_gateway_confirms(self):
        payment = self.void_failed_payment()
        refused = VoidRefused()
        p, released = services.retry_void(payment, self.admin, gateway=refused)
        self.assertEqual((p.status, released), (Payment.Status.VOID_FAILED, False))
        gw = FakeGateway()
        p, released = services.retry_void(payment, self.admin, gateway=gw)
        self.assertEqual((p.status, released), (Payment.Status.VOIDED, True))
        event = OrderEvent.objects.get(order=payment.order)
        self.assertEqual((event.action, event.actor_id), ('void_retried', self.admin.pk))
        # idempotent: nothing left to release, the gateway is not called again
        p, released = services.retry_void(payment, self.admin, gateway=gw)
        self.assertEqual((p.status, released, len(gw.calls)), (Payment.Status.VOIDED, False, 1))

    def test_admin_only(self):
        payment = self.void_failed_payment()
        with self.assertRaises(PermissionDenied):
            services.retry_void(payment, self.staff, gateway=FakeGateway())

    def test_retry_void_view(self):
        payment = self.void_failed_payment()
        login(self.client, self.admin)
        r = self.client.post(reverse('payments:retry_void', args=[payment.pk]), follow=True)
        self.assertContains(r, 'released')
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.VOIDED)
        r = self.client.post(reverse('payments:retry_void', args=[payment.pk]), follow=True)
        self.assertContains(r, 'Nothing to do')


class MarkReconciledTests(FollowupBase):
    """A-I1: a VOID_FAILED hold the admin settled with the gateway (e.g. it was captured, or the
    void can never succeed) leaves the follow-ups list with a required note and an OrderEvent."""

    def test_reconciled_with_a_note_leaves_the_list_and_is_recorded(self):
        payment = self.void_failed_payment()
        with self.assertRaises(services.InvalidNote):
            services.mark_reconciled(payment, self.admin, '   ')
        p, changed = services.mark_reconciled(payment, self.admin, 'Captured by mistake; refunded in the gateway')
        self.assertTrue(changed)
        self.assertEqual(p.status, Payment.Status.VOID_FAILED)      # what happened stays true
        self.assertIsNotNone(p.reconciled_at)
        event = OrderEvent.objects.get(order=payment.order)
        self.assertEqual((event.action, event.actor_id), ('void_reconciled', self.admin.pk))
        self.assertIn('refunded in the gateway', event.note)
        # idempotent: a second submit changes nothing and writes no second event
        p, changed = services.mark_reconciled(payment, self.admin, 'again')
        self.assertFalse(changed)
        self.assertEqual(OrderEvent.objects.filter(order=payment.order).count(), 1)
        # a reconciled hold is not voided again by a stale "Retry void"
        gw = FakeGateway()
        p, released = services.retry_void(payment, self.admin, gateway=gw)
        self.assertEqual((released, gw.calls), (False, []))

    def test_only_void_failed_payments_and_only_admins(self):
        payment = self.void_failed_payment()
        with self.assertRaises(PermissionDenied):
            services.mark_reconciled(payment, self.staff, 'note')
        captured = self.order.confirmed_payment
        p, changed = services.mark_reconciled(captured, self.admin, 'note')
        self.assertFalse(changed)
        self.assertIsNone(p.reconciled_at)

    def test_view_admin_only_and_page_hides_reconciled(self):
        payment = self.void_failed_payment()
        url = reverse('payments:reconcile_void', args=[payment.pk])
        login(self.client, self.staff)
        self.assertEqual(self.client.post(url, {'note': 'x'}).status_code, 403)
        login(self.client, self.admin)
        page = self.client.get(reverse('payments:followups'))
        self.assertContains(page, 'Mark reconciled')
        r = self.client.post(url, {'note': ''}, follow=True)
        self.assertContains(r, 'Please say how the hold was settled')
        payment.refresh_from_db()
        self.assertIsNone(payment.reconciled_at)
        r = self.client.post(url, {'note': 'Expired at the provider on Dec 3'}, follow=True)
        self.assertContains(r, 'marked reconciled')
        self.assertContains(r, 'Nothing to release.')
        self.assertNotContains(r, url)


class FollowupsPageTests(FollowupBase):
    def test_lists_each_kind_masked(self):
        payment = self.void_failed_payment()
        declined = self.declined_refund()
        other = make_paid_order(self.alice)
        unknown = request(self.alice, other, [(other.mask_line.pk, 1)])
        unknown = refund_services.approve(unknown, self.approver, unknown.version)
        Refund.objects.filter(pk=unknown.pk).update(payout_attempted_at=timezone.now() - timedelta(hours=1))
        login(self.client, self.admin)
        r = self.client.get(reverse('payments:followups'))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, payment.order.reference)
        self.assertContains(r, 'Visa •••• 4242')
        self.assertNotContains(r, payment.gateway_ref)
        self.assertNotContains(r, 'tok_ok')
        self.assertContains(r, declined.reference)
        self.assertContains(r, unknown.reference)
        self.assertNotContains(r, 'risk')

    def test_empty_page(self):
        login(self.client, self.admin)
        r = self.client.get(reverse('payments:followups'))
        self.assertContains(r, 'Nothing to release.')
        self.assertContains(r, 'No declined payouts.')


class DeclinedPayoutViewTests(FollowupBase):
    def post(self, name, refund, **data):
        return self.client.post(reverse(f'refunds:{name}', args=[refund.pk]),
                                {'expected_version': refund.version, **data})

    def test_customer_history_counts_a_declined_payout_as_approved(self):
        # A-M2: staff approved it; only the provider refused the payout
        self.declined_refund()
        other = make_paid_order(self.alice)
        r = request(self.alice, other, [(other.mask_line.pk, 1)])
        login(self.client, self.staff)
        page = self.client.get(reverse('refunds:staff_detail', args=[r.pk]))
        self.assertEqual((page.context['history']['approved'], page.context['history']['refunds']), (1, 1))

    def test_staff_see_the_state_but_not_the_actions(self):
        r = self.declined_refund()
        login(self.client, self.staff)
        page = self.client.get(reverse('refunds:staff_detail', args=[r.pk]))
        self.assertContains(page, 'Payout declined by the provider')
        self.assertContains(page, 'Waiting for an admin')
        self.assertNotContains(page, reverse('refunds:staff_retry_payout', args=[r.pk]))
        self.assertEqual(self.post('staff_retry_payout', r, confirm='1').status_code, 403)

    def test_admin_retry_needs_confirm_then_pays_once(self):
        r = self.declined_refund()
        login(self.client, self.admin)
        page = self.client.get(reverse('refunds:staff_detail', args=[r.pk]))
        self.assertContains(page, reverse('refunds:staff_retry_payout', args=[r.pk]))
        self.assertContains(page, reverse('refunds:staff_refunded_outside', args=[r.pk]))
        confirm = self.post('staff_retry_payout', r)
        self.assertContains(confirm, 'Yes, retry payout')
        r.refresh_from_db()
        self.assertEqual(r.status, Refund.Status.PAYOUT_DECLINED)
        done = self.post('staff_retry_payout', r, confirm='1')
        self.assertEqual(done.status_code, 302)
        r.refresh_from_db()
        self.assertEqual((r.status, r.payout_attempt), (Refund.Status.REFUNDED, 2))
        # the same page submitted again is stale: nothing more happens
        again = self.client.post(reverse('refunds:staff_retry_payout', args=[r.pk]),
                                 {'expected_version': r.version - 2, 'confirm': '1'})
        self.assertIn('changed=1', again['Location'])

    def test_admin_records_refund_outside_with_a_note(self):
        r = self.declined_refund()
        login(self.client, self.admin)
        missing = self.post('staff_refunded_outside', r, confirm='1', reason='')
        self.assertEqual(missing.status_code, 400)
        self.assertContains(missing, 'How the money was returned', status_code=400)
        self.post('staff_refunded_outside', r, confirm='1', reason='Cheque mailed by finance')
        r.refresh_from_db()
        self.assertEqual((r.status, r.refunded_outside), (Refund.Status.REFUNDED, True))

    def test_customer_sees_an_approved_refund(self):
        r = self.declined_refund()
        login(self.client, self.alice)
        page = self.client.get(reverse('refunds:detail', args=[r.pk]))
        self.assertContains(page, 'Refund approved')
        self.assertNotContains(page, 'declined')
