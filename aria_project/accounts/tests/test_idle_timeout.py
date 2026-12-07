"""Back-office idle timeout: staff and admin sessions end after ARIA_BACKOFFICE_IDLE_MINUTES
without a request (checked on every request, role read from the database); customers unchanged."""
import time

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from accounts.middleware import SEEN_KEY
from accounts.models import ROLE_ADMIN, ROLE_CUSTOMER, ROLE_STAFF, Account

CONSOLE = reverse('console:home')
HISTORY = reverse('orders:history')
LOGIN = reverse('accounts:login')


def make_account(username, role):
    return Account.objects.create(username=username, password_hash=make_password('Reef-Lantern-2048'),
                                  account_type=role)


class IdleTimeoutTests(TestCase):
    def sign_in(self, account, seen_minutes_ago=None):
        session = self.client.session
        session['account_id'] = account.account_id
        session['username'] = account.username
        if seen_minutes_ago is not None:
            session[SEEN_KEY] = int(time.time() - seen_minutes_ago * 60)
        session.save()

    def test_staff_and_admin_are_signed_out_after_30_idle_minutes(self):
        for role in (ROLE_STAFF, ROLE_ADMIN):
            with self.subTest(role=role):
                self.client = Client()  # a browser of its own per role
                self.sign_in(make_account(f'bo-{role}', role), seen_minutes_ago=31)
                response = self.client.get(CONSOLE)
                self.assertRedirects(response, LOGIN, fetch_redirect_response=False)
                self.assertNotIn('account_id', self.client.session)
                page = self.client.get(LOGIN)
                self.assertContains(page, 'signed out after 30 minutes without activity')

    def test_activity_within_the_limit_keeps_the_session_and_restarts_the_clock(self):
        self.sign_in(make_account('busy', ROLE_STAFF), seen_minutes_ago=29)
        self.assertEqual(self.client.get(CONSOLE).status_code, 200)
        seen = self.client.session[SEEN_KEY]
        self.assertAlmostEqual(seen, time.time(), delta=5)
        # the session store and cookie expire too (a minute of slack for the throttled write)
        self.assertAlmostEqual(self.client.session.get_expiry_age(), 31 * 60, delta=5)

    def test_customers_keep_the_default_session(self):
        shopper = make_account('shopper', ROLE_CUSTOMER)
        self.sign_in(shopper)
        self.assertEqual(self.client.get(HISTORY).status_code, 200)
        self.assertNotIn(SEEN_KEY, self.client.session)
        # even a stale back-office stamp (e.g. a former staff account) never signs a customer out
        self.sign_in(shopper, seen_minutes_ago=300)
        self.assertEqual(self.client.get(HISTORY).status_code, 200)
        self.assertEqual(self.client.session['account_id'], shopper.pk)

    @override_settings(ARIA_BACKOFFICE_IDLE_MINUTES=5)
    def test_limit_is_a_setting(self):
        self.sign_in(make_account('short', ROLE_ADMIN), seen_minutes_ago=6)
        self.assertRedirects(self.client.get(CONSOLE), LOGIN, fetch_redirect_response=False)

    def test_role_is_rechecked_on_every_request(self):
        account = make_account('promoted', ROLE_CUSTOMER)
        self.sign_in(account)
        self.client.get(HISTORY)
        self.assertNotIn(SEEN_KEY, self.client.session)
        Account.objects.filter(pk=account.pk).update(account_type=ROLE_STAFF)
        self.client.get(CONSOLE)
        self.assertIn(SEEN_KEY, self.client.session)

    def test_sign_in_starts_the_clock(self):
        make_account('fresh', ROLE_STAFF)
        response = self.client.post(LOGIN, {'username': 'fresh', 'password': 'Reef-Lantern-2048'})
        self.assertRedirects(response, CONSOLE, fetch_redirect_response=False)
        self.assertAlmostEqual(self.client.session[SEEN_KEY], time.time(), delta=5)

    def test_demoted_account_gets_the_default_session_length_back(self):
        # review fix 7: a staff session demoted to customer kept the 31-minute expiry
        account = make_account('demoted', ROLE_STAFF)
        self.sign_in(account)
        self.client.get(CONSOLE)
        self.assertAlmostEqual(self.client.session.get_expiry_age(), 31 * 60, delta=5)
        Account.objects.filter(pk=account.pk).update(account_type=ROLE_CUSTOMER)
        self.assertEqual(self.client.get(HISTORY).status_code, 200)
        session = self.client.session
        self.assertNotIn(SEEN_KEY, session)
        self.assertEqual(session.get_expiry_age(), settings.SESSION_COOKIE_AGE)

    def test_idle_timeout_applies_to_api_endpoints(self):
        # review fix 10: the chatbot stream (JSON API) answers 401 once the session timed out
        self.sign_in(make_account('api-staff', ROLE_STAFF), seen_minutes_ago=31)
        response = self.client.post(reverse('chatbot:stream'), data='{"message": "hi"}',
                                    content_type='application/json')
        self.assertEqual(response.status_code, 401)
        self.assertNotIn('account_id', self.client.session)
