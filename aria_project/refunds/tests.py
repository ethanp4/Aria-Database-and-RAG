"""Customer refund flow: reason -> items -> confirm -> requested (refunds:request/detail/cancel).

Access rules (customer only, own orders/refunds only), the session draft between steps, the
per-render idempotency key on confirm (invariant 3), duplicate flagging, and that no risk data
reaches a customer page.
"""
import uuid

from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse

from accounts.models import ROLE_ADMIN, ROLE_STAFF
from orders.links import guest_order_url
from orders.models import Order
from orders.tests.test_models import make_order
from orders.tests.test_views import add_item, confirm
from refunds import services
from refunds.models import DuplicateRefundFlag, Refund
from refunds.test_services import make_account, make_paid_order
from refunds.views import MSG_DUPLICATE


def login(client, account):
    session = client.session
    session['account_id'] = account.account_id
    session.save()


def request_url(order, step=None):
    url = reverse('refunds:request', args=[order.pk])
    return f'{url}?step={step}' if step else url


class RefundFlowBase(TestCase):
    def setUp(self):
        self.alice = make_account('alice')
        self.bob = make_account('bob')
        self.order = make_paid_order(self.alice)
        self.mask = self.order.mask_line   # qty 2 @ 50.00
        self.fins = self.order.fins_line   # qty 1 @ 30.00

    def start(self, reason='wrong_size', note='Too small', items=None):
        """Walk reason + items as alice; returns the confirm page response."""
        login(self.client, self.alice)
        self.client.post(request_url(self.order, 'reason'), {'reason': reason, 'note': note})
        data = items if items is not None else {f'item_{self.mask.pk}': 'on', f'qty_{self.mask.pk}': '1'}
        self.client.post(request_url(self.order, 'items'), data)
        return self.client.get(request_url(self.order, 'confirm'))

    def confirm_data(self, page):
        """The confirm form's hidden fields, exactly as rendered."""
        ctx = page.context
        return {
            'idempotency_key': str(ctx['idempotency_key']), 'reason': ctx['reason'], 'note': ctx['note'],
            'items': [f"{line['item'].pk}:{line['chosen']}" for line in ctx['chosen']],
        }

    def new_refund(self):
        return services.request_refund(self.alice, self.order, [(self.mask.pk, 1)], 'wrong_size', '', uuid.uuid4())


class RefundAccessTests(RefundFlowBase):
    def test_anonymous_is_redirected_to_login(self):
        for url in (request_url(self.order), reverse('refunds:detail', args=[1])):
            with self.subTest(url=url):
                r = self.client.get(url)
                self.assertEqual(r.status_code, 302)
                self.assertIn(reverse('accounts:login'), r.url)

    def test_staff_and_admin_get_403(self):
        refund = self.new_refund()
        for role in (ROLE_STAFF, ROLE_ADMIN):
            with self.subTest(role=role):
                login(self.client, make_account(f'u_{role}', role))
                self.assertEqual(self.client.get(request_url(self.order)).status_code, 403)
                self.assertEqual(self.client.get(reverse('refunds:detail', args=[refund.pk])).status_code, 403)
                self.assertEqual(self.client.post(reverse('refunds:cancel', args=[refund.pk])).status_code, 403)

    def test_other_customers_order_is_404_on_every_step_and_post(self):
        login(self.client, self.bob)
        for step in ('reason', 'items', 'confirm'):
            with self.subTest(step=step):
                self.assertEqual(self.client.get(request_url(self.order, step)).status_code, 404)
                self.assertEqual(self.client.post(request_url(self.order, step), {
                    'reason': 'wrong_size', 'idempotency_key': str(uuid.uuid4()),
                    'items': [f'{self.mask.pk}:1'], f'item_{self.mask.pk}': 'on'}).status_code, 404)
        self.assertFalse(Refund.objects.exists())

    def test_guest_order_is_404_for_a_customer(self):
        guest_order = confirm(make_order())
        add_item(guest_order)
        login(self.client, self.alice)
        self.assertEqual(self.client.get(request_url(guest_order)).status_code, 404)

    def test_other_customers_refund_is_404_and_cannot_be_cancelled(self):
        refund = self.new_refund()
        login(self.client, self.bob)
        self.assertEqual(self.client.get(reverse('refunds:detail', args=[refund.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('refunds:cancel', args=[refund.pk])).status_code, 404)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.REQUESTED)

    def test_cancel_is_post_only(self):
        refund = self.new_refund()
        login(self.client, self.alice)
        self.assertEqual(self.client.get(reverse('refunds:cancel', args=[refund.pk])).status_code, 405)


class RefundRequestFlowTests(RefundFlowBase):
    def test_full_flow_creates_one_requested_refund(self):
        page = self.start()
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['step'], 'confirm')
        self.assertContains(page, self.order.reference)
        self.assertContains(page, '•••• 4242')
        self.assertNotContains(page, 'tok_ok')
        r = self.client.post(request_url(self.order, 'confirm'), self.confirm_data(page))
        refund = Refund.objects.get()
        self.assertRedirects(r, reverse('refunds:detail', args=[refund.pk]), fetch_redirect_response=False)
        self.assertEqual(refund.status, Refund.Status.REQUESTED)
        self.assertEqual(refund.reason, 'wrong_size')
        self.assertEqual(refund.customer_note, 'Too small')
        self.assertEqual([(i.order_item_id, i.quantity) for i in refund.items.all()], [(self.mask.pk, 1)])
        # the draft is gone once the request is made
        self.assertNotIn(f'refund_draft:{self.order.pk}', self.client.session)
        detail = self.client.get(r.url)
        self.assertContains(detail, 'Refund requested')
        self.assertContains(detail, refund.reference)
        self.assertContains(detail, 'This is not a refund approval.')

    def test_resubmitted_confirm_creates_nothing_new(self):
        page = self.start()
        data = self.confirm_data(page)
        first = self.client.post(request_url(self.order, 'confirm'), data)
        second = self.client.post(request_url(self.order, 'confirm'), data)
        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(first.url, second.url)
        self.assertFalse(DuplicateRefundFlag.objects.exists())

    def test_each_confirm_render_has_a_new_key(self):
        page = self.start()
        again = self.client.get(request_url(self.order, 'confirm'))
        self.assertNotEqual(page.context['idempotency_key'], again.context['idempotency_key'])
        self.assertContains(page, f'name="idempotency_key" value="{page.context["idempotency_key"]}"')
        self.assertContains(page, 'data-once-submit')

    def test_second_form_for_the_same_items_is_rejected_and_flagged(self):
        # both units of the mask: nothing is left to refund after the first submission
        page = self.start(items={f'item_{self.mask.pk}': 'on', f'qty_{self.mask.pk}': '2'})
        other_tab = self.client.get(request_url(self.order, 'confirm'))
        self.client.post(request_url(self.order, 'confirm'), self.confirm_data(page))
        r = self.client.post(request_url(self.order, 'confirm'), self.confirm_data(other_tab))
        self.assertRedirects(r, reverse('orders:detail', args=[self.order.pk]), fetch_redirect_response=False)
        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(DuplicateRefundFlag.objects.count(), 1)
        self.assertIn(MSG_DUPLICATE, [m.message for m in get_messages(r.wsgi_request)])

    def test_confirm_posts_are_rate_limited_per_account(self):
        # A-M8: each refused duplicate still costs a database write; cap the confirms per account
        from django.core.cache import cache
        from django.test import override_settings
        cache.clear()
        page = self.start(items={f'item_{self.mask.pk}': 'on', f'qty_{self.mask.pk}': '2'})
        with override_settings(ARIA_RATE_LIMITS={'refund_request': (2, 3600)}):
            self.client.post(request_url(self.order, 'confirm'), self.confirm_data(page))
            data = self.confirm_data(page)
            for _ in range(2):
                data['idempotency_key'] = str(uuid.uuid4())
                r = self.client.post(request_url(self.order, 'confirm'), data)
        self.assertEqual(r.status_code, 429)
        self.assertContains(r, 'Too many refund requests', status_code=429)
        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(DuplicateRefundFlag.objects.count(), 1)
        cache.clear()

    def test_reason_is_required_and_note_is_capped(self):
        login(self.client, self.alice)
        r = self.client.post(request_url(self.order, 'reason'), {'reason': 'bogus'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context['errors']['reason'], 'Please choose a reason.')
        r = self.client.post(request_url(self.order, 'reason'),
                             {'reason': 'damaged', 'note': 'x' * (services.MAX_NOTE_LENGTH + 1)})
        self.assertIn('note', r.context['errors'])

    def test_items_step_rejects_bad_quantities(self):
        login(self.client, self.alice)
        self.client.post(request_url(self.order, 'reason'), {'reason': 'damaged'})
        for qty in ('0', '3', '-1', 'two', '1.5', ''):
            with self.subTest(qty=qty):
                r = self.client.post(request_url(self.order, 'items'),
                                     {f'item_{self.mask.pk}': 'on', f'qty_{self.mask.pk}': qty})
                self.assertEqual(r.status_code, 200)
                self.assertIn(self.mask.pk, r.context['item_errors'])
        r = self.client.post(request_url(self.order, 'items'), {})
        self.assertEqual(r.context['errors']['items'], 'Please choose at least one item.')

    def test_tampered_confirm_items_never_create_a_refund(self):
        page = self.start()
        for items in (['abc'], [f'{self.mask.pk}:x'], [f'{self.mask.pk}:9'], ['999999:1'], []):
            with self.subTest(items=items):
                data = {**self.confirm_data(page), 'items': items, 'idempotency_key': str(uuid.uuid4())}
                r = self.client.post(request_url(self.order, 'confirm'), data)
                self.assertEqual(r.status_code, 200)
                self.assertTrue(r.context['error'])
        self.assertFalse(Refund.objects.exists())

    def test_later_steps_need_the_earlier_ones(self):
        login(self.client, self.alice)
        r = self.client.get(request_url(self.order, 'confirm'))
        self.assertRedirects(r, request_url(self.order, 'reason'), fetch_redirect_response=False)
        self.client.post(request_url(self.order, 'reason'), {'reason': 'damaged'})
        r = self.client.get(request_url(self.order, 'confirm'))
        self.assertRedirects(r, request_url(self.order, 'items'), fetch_redirect_response=False)

    def test_unknown_step_falls_back_to_reason(self):
        login(self.client, self.alice)
        r = self.client.get(request_url(self.order, 'approved'))
        self.assertEqual(r.context['step'], 'reason')

    def test_not_shipped_or_outside_window_is_blocked(self):
        cases = {
            'confirmed, not shipped': make_paid_order(self.alice, status=Order.Status.CONFIRMED),
            'outside 30 days': make_paid_order(self.alice, created_days_ago=60, delivered_days_ago=45),
        }
        login(self.client, self.alice)
        for label, order in cases.items():
            with self.subTest(label):
                r = self.client.get(request_url(order))
                self.assertEqual(r.context['step'], 'blocked')
                self.assertContains(r, 'start a refund for this order')
                self.assertNotContains(r, 'name="reason"')

    def test_no_risk_data_on_customer_pages(self):
        page = self.start()
        self.client.post(request_url(self.order, 'confirm'), self.confirm_data(page))
        refund = Refund.objects.get()
        Refund.objects.filter(pk=refund.pk).update(
            risk_score=87, risk_level='high',
            risk_factors=[{'code': 'x', 'label': 'Sentinel factor', 'points': 87}])
        pages = [self.client.get(reverse('refunds:detail', args=[refund.pk])),
                 self.client.get(reverse('orders:detail', args=[self.order.pk])),
                 self.client.get(reverse('orders:history'))]
        for r in pages:
            self.assertEqual(r.status_code, 200)
            main = r.content.decode().split('<main', 1)[1].split('</main>', 1)[0]
            for text in ('Sentinel factor', 'risk', 'Risk'):
                self.assertNotIn(text, main)


class RefundCancelTests(RefundFlowBase):
    def setUp(self):
        super().setUp()
        self.refund = self.new_refund()
        login(self.client, self.alice)

    def test_customer_cancels_own_requested_refund_once(self):
        url = reverse('refunds:cancel', args=[self.refund.pk])
        r = self.client.post(url)
        self.assertRedirects(r, reverse('refunds:detail', args=[self.refund.pk]))
        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, Refund.Status.CANCELLED)
        # a second click is harmless
        r = self.client.post(url)
        self.assertEqual(r.status_code, 302)
        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, Refund.Status.CANCELLED)

    def test_cancel_button_only_while_requested(self):
        detail = reverse('refunds:detail', args=[self.refund.pk])
        self.assertContains(self.client.get(detail), 'Cancel this request')
        staff = make_account('sam', ROLE_STAFF)
        services.approve(self.refund, staff, self.refund.version)
        self.assertNotContains(self.client.get(detail), 'Cancel this request')
        self.client.post(reverse('refunds:cancel', args=[self.refund.pk]))
        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, Refund.Status.APPROVED)


class RefundEntryPointTests(RefundFlowBase):
    def test_shipped_order_links_to_refund_request(self):
        login(self.client, self.alice)
        for page in (reverse('orders:detail', args=[self.order.pk]), reverse('orders:history')):
            with self.subTest(page=page):
                self.assertContains(self.client.get(page), request_url(self.order))

    def test_order_with_a_refund_shows_its_status(self):
        refund = self.new_refund()
        login(self.client, self.alice)
        for page in (reverse('orders:detail', args=[self.order.pk]), reverse('orders:history')):
            with self.subTest(page=page):
                self.assertContains(self.client.get(page), 'Refund requested')
        self.assertContains(self.client.get(reverse('orders:detail', args=[self.order.pk])),
                            reverse('refunds:detail', args=[refund.pk]))

    def test_unshipped_order_detail_has_no_refund_link(self):
        login(self.client, self.alice)
        for status in ('PENDING_PAYMENT', 'PAYMENT_FAILED', 'OUT_OF_STOCK'):
            with self.subTest(status=status):
                order = make_order(account=self.alice, status=status)
                r = self.client.get(reverse('orders:detail', args=[order.pk]))
                self.assertNotContains(r, reverse('refunds:request', args=[order.pk]))
        order = confirm(make_order(account=self.alice))
        r = self.client.get(reverse('orders:detail', args=[order.pk]))
        self.assertNotContains(r, reverse('refunds:request', args=[order.pk]))

    def test_old_order_has_no_refund_link(self):
        old = make_paid_order(self.alice, created_days_ago=60, delivered_days_ago=45)
        login(self.client, self.alice)
        self.assertNotContains(self.client.get(reverse('orders:detail', args=[old.pk])), request_url(old))

    def test_guest_order_page_has_no_refund_link(self):
        order = confirm(make_order())
        r = self.client.get(guest_order_url(order))
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, 'Request a refund')
