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

    def test_undo_sets_the_quantity_back_without_a_banner(self):
        self.add()
        response = self.client.post(reverse('cart:update', args=[self.suit.pk]), {'quantity': 0}, **JSON)
        self.assertEqual(response.json(), {'product_id': self.suit.pk, 'quantity': 0, 'cart_count': 0})
        self.assertNotIn(REMOVED_KEY, self.client.session)

    def test_bad_quantity_is_a_json_400(self):
        self.assertEqual(self.add(qty=0).status_code, 400)
        response = self.client.post(reverse('cart:update', args=[self.suit.pk]), {'quantity': -1}, **JSON)
        self.assertEqual(response.status_code, 400)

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
