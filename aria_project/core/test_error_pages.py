"""Branded 404 and 500 pages (E2E S1: every 404 was Django's debug page listing the URLconf)."""
from django.test import RequestFactory, TestCase, override_settings
from django.views import defaults

from accounts.models import ROLE_STAFF, Account
from orders.tests.test_views import login


@override_settings(DEBUG=False)
class ErrorPageTests(TestCase):
    def test_404_uses_the_branded_template_without_url_patterns(self):
        response = self.client.get('/no-such-page/')
        self.assertEqual(response.status_code, 404)
        self.assertTemplateUsed(response, '404.html')
        self.assertContains(response, 'We can’t find that page', status_code=404)
        self.assertContains(response, 'href="/browse/"', status_code=404)
        for leak in ('URLconf', 'analytics/', 'staff/refunds', 'Using the URLconf'):
            self.assertNotContains(response, leak, status_code=404)

    def test_404_for_staff_links_back_to_the_console(self):
        login(self.client, Account.objects.create(username='clerk404', password_hash='x', account_type=ROLE_STAFF))
        response = self.client.get('/no-such-page/')
        self.assertContains(response, 'Back to console Home', status_code=404)

    def test_500_is_standalone_and_branded(self):
        # Django renders 500.html with an empty context (no request, no context processors)
        response = defaults.server_error(RequestFactory().get('/'))
        self.assertEqual(response.status_code, 500)
        body = response.content.decode()
        self.assertIn('Something went wrong on our side', body)
        self.assertIn('/static/css/aria.css', body)
        self.assertNotIn('Traceback', body)
