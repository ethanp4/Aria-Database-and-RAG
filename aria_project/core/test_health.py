"""GET /healthz: public, cheap DB check, works for platform probes (IP Host header, plain HTTP)."""
from unittest import mock

from django.db import OperationalError
from django.test import TestCase, override_settings
from django.urls import reverse

from . import health


class HealthzTests(TestCase):
    def test_url_and_ok_response(self):
        self.assertEqual(reverse('core:healthz'), '/healthz')
        r = self.client.get('/healthz')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {'status': 'ok', 'database': 'ok'})
        self.assertIn('no-store', r['Cache-Control'])

    def test_database_down_is_503_without_details(self):
        with mock.patch.object(health, '_database_ok', side_effect=OperationalError('password=secret')), \
                self.assertLogs('core.health', level='ERROR'):
            r = self.client.get('/healthz')
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json(), {'status': 'unavailable', 'database': 'unavailable'})
        self.assertNotIn(b'secret', r.content)

    @override_settings(ALLOWED_HOSTS=['aria.example.com'], SECURE_SSL_REDIRECT=True)
    def test_probe_by_container_ip_over_http_is_answered(self):
        # other paths reject the unknown host / redirect to https; the probe must still get 200
        self.assertEqual(self.client.get('/healthz', HTTP_HOST='10.0.0.12:8000').status_code, 200)
        self.assertEqual(self.client.get('/', HTTP_HOST='10.0.0.12:8000').status_code, 400)

    def test_only_get_and_head(self):
        self.assertEqual(self.client.head('/healthz').status_code, 200)
        self.assertEqual(self.client.post('/healthz').status_code, 405)

    def test_no_session_or_cookies(self):
        r = self.client.get('/healthz')
        self.assertEqual(r.cookies, {})


@override_settings(ARIA_HEALTHZ_TOKEN='probe-secret-123')
class HealthzTokenTests(TestCase):
    """With ARIA_HEALTHZ_TOKEN set, only the platform probe (sending it) learns about the database."""

    def test_without_the_token_200_and_no_database_check(self):
        with mock.patch.object(health, '_database_ok', side_effect=OperationalError('down')) as check:
            r = self.client.get('/healthz')
            wrong = self.client.get('/healthz', HTTP_X_ARIA_HEALTHZ_TOKEN='guess')
        self.assertEqual((r.status_code, wrong.status_code), (200, 200))
        self.assertEqual(r.json(), {'status': 'ok'})
        self.assertEqual(wrong.json(), {'status': 'ok'})
        check.assert_not_called()

    def test_with_the_token_the_database_is_checked(self):
        ok = self.client.get('/healthz', HTTP_X_ARIA_HEALTHZ_TOKEN='probe-secret-123')
        self.assertEqual(ok.json(), {'status': 'ok', 'database': 'ok'})
        with mock.patch.object(health, '_database_ok', side_effect=OperationalError('down')), \
                self.assertLogs('core.health', level='ERROR'):
            down = self.client.get('/healthz', HTTP_X_ARIA_HEALTHZ_TOKEN='probe-secret-123')
        self.assertEqual(down.status_code, 503)
