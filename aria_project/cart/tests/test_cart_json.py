"""Ask Aria approve/undo (AI-10, 2104:41..44) use the normal CSRF-protected cart endpoints with
Accept: application/json; the assistant itself never writes (assistant/tests/test_views.py)."""
from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import ROLE_STAFF, Account
from cart.views import REMOVED_KEY
from orders.tests.test_views import login

from .test_cart import make_product

JSON = {'HTTP_ACCEPT': 'application/json'}


class CartJsonTests(TestCase):
    def setUp(self):
        self.suit = make_product('WET-MT', 'Pacific 7 mm wetsuit — MT', '279.95', stock=4)

    def add(self, client=None, qty=1):
        return (client or self.client).post(reverse('cart:add', args=[self.suit.pk]), {'quantity': qty}, **JSON)

    def test_add_reports_the_previous_and_new_quantity(self):
        self.assertEqual(self.add().json(), {'product_id': self.suit.pk, 'name': self.suit.name, 'previous': 0,
                                             'quantity': 1, 'cart_count': 1})
        self.assertEqual(self.add().json()['previous'], 1)

    def undo(self, client=None, **fields):
        return (client or self.client).post(reverse('cart:update', args=[self.suit.pk]), fields, **JSON)

    def test_undo_sets_the_quantity_back_without_a_banner(self):
        self.add()
        response = self.undo(quantity=0, expected=1)
        self.assertEqual(response.json(), {'product_id': self.suit.pk, 'quantity': 0, 'cart_count': 0})
        self.assertNotIn(REMOVED_KEY, self.client.session)

    def test_undo_is_refused_when_the_cart_changed_since(self):
        self.add()
        self.add(qty=2)  # e.g. the cart page or another tab: the line is now 3, not the 1 Aria added
        response = self.undo(quantity=0, expected=1)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['quantity'], 3)
        self.assertIn('error', response.json())
        self.assertEqual(self.client.session['cart'], {str(self.suit.pk): 3})  # nothing changed

    def test_undo_after_the_line_was_removed_elsewhere_is_refused(self):
        self.add()
        self.client.post(reverse('cart:update', args=[self.suit.pk]), {'quantity': 0})  # cart page remove
        self.assertEqual(self.undo(quantity=0, expected=1).status_code, 409)

    def test_undo_back_to_an_earlier_quantity_when_it_matches(self):
        self.add(qty=2)
        self.add()
        response = self.undo(quantity=2, expected=3)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session['cart'], {str(self.suit.pk): 2})

    def test_bad_quantity_is_a_json_400(self):
        self.assertEqual(self.add(qty=0).status_code, 400)
        for fields in ({'quantity': -1, 'expected': 1}, {'quantity': 0}, {'quantity': 0, 'expected': 'x'},
                       {'quantity': 0, 'expected': -1}):
            with self.subTest(fields=fields):
                self.assertEqual(self.undo(**fields).status_code, 400)

    def test_undo_still_needs_csrf_and_is_customer_or_guest(self):
        self.add()
        self.assertEqual(self.undo(Client(enforce_csrf_checks=True), quantity=0, expected=1).status_code, 403)
        login(self.client, Account.objects.create(username='stf2', password_hash='x', account_type=ROLE_STAFF))
        self.assertEqual(self.undo(quantity=0, expected=0).status_code, 403)

    def test_inactive_product_404(self):
        self.suit.is_active = False
        self.suit.save()
        self.assertEqual(self.add().status_code, 404)

    def test_csrf_is_still_required(self):
        self.assertEqual(self.add(Client(enforce_csrf_checks=True)).status_code, 403)

    def test_staff_still_403(self):
        login(self.client, Account.objects.create(username='stf', password_hash='x', account_type=ROLE_STAFF))
        self.assertEqual(self.add().status_code, 403)

    def test_html_form_posts_still_redirect(self):
        response = self.client.post(reverse('cart:add', args=[self.suit.pk]), {'quantity': 1})
        self.assertRedirects(response, reverse('products:detail', args=[self.suit.pk]), fetch_redirect_response=False)
