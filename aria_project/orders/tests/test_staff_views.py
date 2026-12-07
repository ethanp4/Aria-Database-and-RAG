from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import Account, Profile
from orders import staff_views
from orders.models import Carrier, Order
from orders.tests.test_models import make_order, make_payment
from orders.tests.test_views import add_item, confirm, login


def make_staff(username='staff1', role='staff'):
    return Account.objects.create(username=username, password_hash='x', account_type=role)


class StaffOrderViewTests(TestCase):
    def setUp(self):
        self.staff = make_staff()
        self.customer = Account.objects.create(username='cust1', password_hash='x')
        self.carrier = Carrier.objects.create(name='UPS')

    def test_staff_list_shows_customer_and_guest_orders_and_filters_by_status(self):
        login(self.client, self.staff)
        mine = make_order(account=self.customer, contact_name='Casey Customer')
        guest = make_order(account=None, contact_name='Gina Guest')
        confirm(guest)
        response = self.client.get(reverse('orders:staff_list'))
        self.assertContains(response, mine.reference)
        self.assertContains(response, guest.reference)
        self.assertContains(response, 'Casey Customer')
        self.assertContains(response, '(Guest)')
        self.assertContains(response, 'Gina Guest')
        response = self.client.get(reverse('orders:staff_list'), {'status': 'CONFIRMED'})
        self.assertContains(response, guest.reference)
        self.assertNotContains(response, mine.reference)

    def test_admin_can_view_list(self):
        login(self.client, make_staff('boss', 'admin'))
        self.assertEqual(self.client.get(reverse('orders:staff_list')).status_code, 200)

    def test_customer_gets_403_on_staff_order_pages(self):
        login(self.client, self.customer)
        order = make_order(account=self.customer)
        self.assertEqual(self.client.get(reverse('orders:staff_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('orders:staff_detail', args=[order.pk])).status_code, 403)
        r = self.client.post(reverse('orders:staff_mark_shipped', args=[order.pk]),
                             {'carrier': self.carrier.pk, 'tracking_number': 'X1'})
        self.assertEqual(r.status_code, 403)

    def test_anonymous_redirected_to_login(self):
        order = make_order()
        for url in (reverse('orders:staff_list'), reverse('orders:staff_detail', args=[order.pk])):
            self.assertRedirects(self.client.get(url), reverse('accounts:login'))

    def test_staff_order_detail_shows_masked_payment_only(self):
        login(self.client, self.staff)
        order = make_order(account=None, risk_score='12.50')
        p = make_payment(order, token='tok_ok')
        Order.objects.filter(pk=order.pk).update(status='CONFIRMED', confirmed_payment=p)
        add_item(order)
        response = self.client.get(reverse('orders:staff_detail', args=[order.pk]))
        self.assertContains(response, '•••• 4242')
        self.assertNotContains(response, 'tok_ok')
        self.assertContains(response, 'guest@example.com')
        self.assertContains(response, '12.50')

    def test_customer_pages_never_show_risk_score(self):
        order = make_order(account=self.customer, risk_score='77.77')
        login(self.client, self.customer)
        response = self.client.get(reverse('orders:detail', args=[order.pk]))
        self.assertNotContains(response, '77.77')

    def test_mark_shipped_sets_carrier_and_tracking(self):
        login(self.client, self.staff)
        order = confirm(make_order())
        r = self.client.post(reverse('orders:staff_mark_shipped', args=[order.pk]),
                             {'carrier': self.carrier.pk, 'tracking_number': '  1Z999  '})
        self.assertRedirects(r, reverse('orders:staff_detail', args=[order.pk]))
        order.refresh_from_db()
        self.assertEqual(order.status, 'SHIPPED')
        self.assertEqual(order.carrier, self.carrier)
        self.assertEqual(order.tracking_number, '1Z999')

    def test_mark_shipped_requires_post(self):
        login(self.client, self.staff)
        order = confirm(make_order())
        r = self.client.get(reverse('orders:staff_mark_shipped', args=[order.pk]))
        self.assertEqual(r.status_code, 405)

    def test_mark_shipped_rejects_unconfirmed_order(self):
        login(self.client, self.staff)
        order = make_order(status='PAYMENT_FAILED')
        r = self.client.post(reverse('orders:staff_mark_shipped', args=[order.pk]),
                             {'carrier': self.carrier.pk, 'tracking_number': 'X1'}, follow=True)
        self.assertContains(r, 'Only confirmed orders can be marked as shipped.')
        order.refresh_from_db()
        self.assertEqual(order.status, 'PAYMENT_FAILED')
        self.assertIsNone(order.carrier)

    def test_mark_shipped_rejects_blank_tracking(self):
        login(self.client, self.staff)
        order = confirm(make_order())
        self.client.post(reverse('orders:staff_mark_shipped', args=[order.pk]),
                         {'carrier': self.carrier.pk, 'tracking_number': '   '})
        order.refresh_from_db()
        self.assertEqual(order.status, 'CONFIRMED')

    def test_mark_shipped_twice_is_rejected(self):
        login(self.client, self.staff)
        order = confirm(make_order())
        url = reverse('orders:staff_mark_shipped', args=[order.pk])
        self.client.post(url, {'carrier': self.carrier.pk, 'tracking_number': 'A1'})
        self.client.post(url, {'carrier': self.carrier.pk, 'tracking_number': 'B2'})
        order.refresh_from_db()
        self.assertEqual(order.tracking_number, 'A1')

    def test_staff_list_query_count_constant(self):
        login(self.client, self.staff)
        url = reverse('orders:staff_list')

        def count_queries():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client.get(url).status_code, 200)
            return len(ctx)

        for i in range(3):
            make_order(account=self.customer if i % 2 else None)
        self.client.get(url)
        small = count_queries()
        for i in range(27):
            make_order(account=self.customer if i % 2 else None)
        self.assertEqual(count_queries(), small)


class ConsoleOrderTests(TestCase):
    """Console Orders (Task 4): search, payment filter, refunds on the order, masked card."""

    def setUp(self):
        self.staff = make_staff()
        self.customer = Account.objects.create(username='cust1', password_hash='x')
        login(self.client, self.staff)

    def test_search_by_order_reference_and_email(self):
        a = make_order(account=None, contact_name='Gina Guest', contact_email='gina@example.com')
        b = make_order(account=None, contact_name='Other Person', contact_email='other@example.com')
        for q in (a.reference, str(a.pk), 'gina@example', 'Gina'):
            with self.subTest(q=q):
                rows = self.client.get(reverse('orders:staff_list'), {'q': q}).context['rows']
                self.assertEqual([o.pk for o in rows], [a.pk])
        self.assertNotIn(b.pk, [o.pk for o in self.client.get(reverse('orders:staff_list'), {'q': a.reference}).context['rows']])

    def test_search_by_username_and_profile_name_both_query_shapes(self):
        """Account-side matches (username, profile first/last name) use an id list, or a subquery
        when a name matches more accounts than ACCOUNT_MATCH_CAP; both give the same rows."""
        Profile.objects.create(account=self.customer, first_name='Marlin', last_name='Reefwalker',
                               email='cust1@example.test')
        mine = make_order(account=self.customer, contact_name='Ship To Someone', contact_email='x@example.com')
        make_order(account=None, contact_name='Other Person', contact_email='other@example.com')
        for cap in (staff_views.ACCOUNT_MATCH_CAP, 0):
            for q in ('cust1', 'CUST1', 'marlin', 'Reefwalker', 'Marlin Reefwalker'):
                with self.subTest(cap=cap, q=q), mock.patch.object(staff_views, 'ACCOUNT_MATCH_CAP', cap):
                    rows = self.client.get(reverse('orders:staff_list'), {'q': q}).context['rows']
                    self.assertEqual([o.pk for o in rows], [mine.pk])

    def _orders_at(self, n, **kw):
        """n orders, newest first by (created_at, order_id); every third shares a timestamp."""
        from datetime import timedelta

        from django.utils import timezone
        base = timezone.now() - timedelta(days=1)
        made = []
        for i in range(n):
            order = make_order(account=None, **kw)
            Order.objects.filter(pk=order.pk).update(created_at=base - timedelta(minutes=i // 3))
            made.append(order.pk)
        return list(Order.objects.filter(pk__in=made).order_by('-created_at', '-order_id').values_list('pk', flat=True))

    def _page(self, **params):
        response = self.client.get(reverse('orders:staff_list'), params)
        self.assertEqual(response.status_code, 200)
        return response

    def test_keyset_pages_walk_every_order_once_forward_and_back(self):
        """Next/Previous carry the last/first row's (created_at, order_id): no OFFSET, no gaps or
        repeats when orders share a timestamp, and the same pages walking back."""
        expected = self._orders_at(staff_views.PER_PAGE * 2 + 7)
        pages, response = [], self._page()
        self.assertFalse(response.context['has_prev'])
        while True:
            pages.append([o.pk for o in response.context['rows']])
            if not response.context['has_next']:
                break
            self.assertTrue(response.context['has_prev'] or len(pages) == 1)
            response = self._page(after=response.context['next_cursor'])
        self.assertEqual([len(p) for p in pages], [staff_views.PER_PAGE, staff_views.PER_PAGE, 7])
        self.assertEqual([pk for page in pages for pk in page], expected)
        back = []
        while response.context['has_prev']:
            response = self._page(before=response.context['prev_cursor'])
            back.insert(0, [o.pk for o in response.context['rows']])
        self.assertEqual(back, pages[:-1])
        self.assertFalse(response.context['has_prev'])
        self.assertTrue(response.context['has_next'])

    def test_only_the_first_page_counts_and_later_pages_run_no_count(self):
        self._orders_at(staff_views.PER_PAGE + 5)
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as first_page:
            first = self._page()
        self.assertEqual(first.context['total'], staff_views.PER_PAGE + 5)
        self.assertTrue(any('COUNT(' in q['sql'] for q in first_page.captured_queries))
        with CaptureQueriesContext(connection) as next_page:
            second = self._page(after=first.context['next_cursor'])
        self.assertIsNone(second.context['total'])
        self.assertEqual(len(second.context['rows']), 5)
        self.assertFalse(any('COUNT(' in q['sql'] or 'OFFSET' in q['sql'] for q in next_page.captured_queries))
        self.assertEqual(len(next_page), len(first_page) - 1)

    def test_paging_keeps_the_filters_and_search(self):
        paid = [confirm(make_order(account=None, contact_name='Pat Paid')).pk for _ in range(staff_views.PER_PAGE + 2)]
        make_order(account=None, contact_name='Pat Pending')
        first = self._page(q='Pat', status='CONFIRMED')
        link = first.context['query']
        self.assertIn('q=Pat', link)
        self.assertIn('status=CONFIRMED', link)
        self.assertNotIn('after=', link)
        second = self._page(q='Pat', status='CONFIRMED', after=first.context['next_cursor'])
        seen = [o.pk for o in first.context['rows']] + [o.pk for o in second.context['rows']]
        self.assertEqual(sorted(seen), sorted(paid))
        from django.utils.html import escape
        self.assertContains(first, f'?{escape(link)}&amp;after={first.context["next_cursor"]}')

    def test_a_cursor_past_the_end_offers_the_first_page(self):
        self._orders_at(3)
        response = self._page(status='CONFIRMED', after='1-1')     # older than every order
        self.assertEqual(list(response.context['rows']), [])
        self.assertContains(response, 'Back to first page')
        self.assertContains(response, 'href="?status=CONFIRMED"')

    def test_a_bad_cursor_shows_the_first_page(self):
        expected = self._orders_at(3)
        for bad in ('x', '123', '1-2-3', '-5-1', '99999999999999999999-1'):
            with self.subTest(cursor=bad):
                response = self._page(after=bad)
                self.assertEqual([o.pk for o in response.context['rows']], expected)

    def test_a_hold_whose_release_failed_is_not_shown_as_not_charged(self):
        # A-M1: an out-of-stock order whose void failed may still have a hold on the card
        order = make_order(status=Order.Status.OUT_OF_STOCK)
        payment = make_payment(order, status='VOID_FAILED')
        rows = self.client.get(reverse('orders:staff_list')).context['rows']
        row = next(o for o in rows if o.pk == order.pk)
        self.assertEqual((row.payment_label, row.payment_tone), ('Hold not released', 'warning'))
        page = self.client.get(reverse('orders:staff_detail', args=[order.pk]))
        self.assertContains(page, 'Hold not released')
        # once an admin reconciled it, the hold is settled
        type(payment).objects.filter(pk=payment.pk).update(reconciled_at=order.created_at)
        rows = self.client.get(reverse('orders:staff_list')).context['rows']
        row = next(o for o in rows if o.pk == order.pk)
        self.assertEqual((row.payment_label, row.payment_tone), ('Hold reconciled', 'neutral'))
        # an ordinary failed checkout is still "Failed" / an out-of-stock one "Not charged"
        plain = make_order(status=Order.Status.OUT_OF_STOCK)
        rows = self.client.get(reverse('orders:staff_list')).context['rows']
        self.assertEqual(next(o for o in rows if o.pk == plain.pk).payment_label, 'Not charged')

    def test_payment_filter(self):
        paid = confirm(make_order())
        pending = make_order()
        rows = self.client.get(reverse('orders:staff_list'), {'payment': 'paid'}).context['rows']
        self.assertEqual([o.pk for o in rows], [paid.pk])
        rows = self.client.get(reverse('orders:staff_list'), {'payment': 'pending'}).context['rows']
        self.assertEqual([o.pk for o in rows], [pending.pk])

    def test_detail_lists_refunds_on_the_order(self):
        from refunds.test_services import make_paid_order, request
        order = make_paid_order(self.customer)
        refund = request(self.customer, order, [(order.mask_line.pk, 1)])
        page = self.client.get(reverse('orders:staff_detail', args=[order.pk]))
        self.assertContains(page, refund.reference)
        self.assertContains(page, f'Review {refund.reference}')
        self.assertContains(page, '•••• 4242')
        self.assertContains(page, 'Never stored')
        self.assertNotContains(page, 'tok_ok')
