"""CSP violation reports: POST /csp-report/ (report-uri and report-to formats), rate limited,
size capped, logged at WARNING as a short summary (never the request body)."""
import json

from django.conf import settings
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from . import csp_report

URL = reverse('core:csp_report')

LEGACY = {'csp-report': {
    'document-uri': 'https://aria.example.com/orders/guest/12/s3cretkey/?q=private#frag',
    'violated-directive': 'script-src-elem',
    'effective-directive': 'script-src-elem',
    'blocked-uri': 'https://evil.example.net/x.js?token=abc',
    'source-file': 'https://aria.example.com/static/js/app.js',
    'line-number': 12,
    'script-sample': 'alert("card 4242 4242 4242 4242")',
}}
REPORT_TO = [{
    'type': 'csp-violation', 'age': 10, 'url': 'https://aria.example.com/cart/',
    'body': {'documentURL': 'https://aria.example.com/cart/?promo=1', 'effectiveDirective': 'img-src',
             'blockedURL': 'https://tracker.example.org/p.gif', 'disposition': 'enforce',
             'sample': 'secret-sample-text'},
}]


def send(client, payload, content_type='application/csp-report', **extra):
    body = payload if isinstance(payload, (bytes, str)) else json.dumps(payload)
    return client.post(URL, data=body, content_type=content_type, **extra)


class CspReportTests(TestCase):
    def setUp(self):
        cache.clear()
        # browsers send reports without a CSRF token
        self.client = Client(enforce_csrf_checks=True)

    def test_url_matches_the_policy(self):
        self.assertEqual(URL, settings.ARIA_CSP_REPORT_PATH)
        self.assertEqual(settings.SECURE_CSP['report-uri'], [URL])

    def test_report_uri_format_is_logged_as_a_summary(self):
        with self.assertLogs('core.csp_report', level='WARNING') as logs:
            response = send(self.client, LEGACY)
        self.assertEqual(response.status_code, 204)
        line = '\n'.join(logs.output)
        self.assertIn('script-src-elem', line)
        self.assertIn('https://evil.example.net/x.js', line)
        # no query strings, fragments, samples or guest-link secrets
        for secret in ('token=abc', 'q=private', 'frag', '4242', 's3cretkey'):
            self.assertNotIn(secret, line)
        self.assertIn('/orders/guest/12/[redacted]', line)

    def test_verify_email_link_in_a_report_is_redacted(self):
        report = {'csp-report': {'document-uri': 'https://aria.example.com/verify-email/secret-token:1x:sig/',
                                 'violated-directive': 'img-src', 'blocked-uri': 'inline'}}
        with self.assertLogs('core.csp_report', level='WARNING') as logs:
            send(self.client, report)
        line = ' '.join(logs.output)
        self.assertIn('/verify-email/[redacted]/', line)
        self.assertNotIn('secret-token', line)

    def test_report_to_format_is_logged(self):
        with self.assertLogs('core.csp_report', level='WARNING') as logs:
            response = send(self.client, REPORT_TO, content_type='application/reports+json')
        self.assertEqual(response.status_code, 204)
        line = '\n'.join(logs.output)
        self.assertIn('img-src', line)
        self.assertIn('https://tracker.example.org/p.gif', line)
        self.assertNotIn('promo=1', line)
        self.assertNotIn('secret-sample-text', line)

    def test_a_batch_logs_at_most_a_few_reports(self):
        with self.assertLogs('core.csp_report', level='WARNING') as logs:
            send(self.client, REPORT_TO * 50, content_type='application/reports+json')
        self.assertEqual(len(logs.output), csp_report.MAX_REPORTS_PER_REQUEST)

    def test_oversized_body_is_refused_unread(self):
        big = json.dumps({'csp-report': {'blocked-uri': 'x' * (csp_report.MAX_BODY_BYTES + 10)}})
        with self.assertNoLogs('core.csp_report', level='WARNING'):
            response = send(self.client, big)
        self.assertEqual(response.status_code, 413)

    def test_garbage_is_a_400_and_not_logged(self):
        with self.assertNoLogs('core.csp_report', level='WARNING'):
            self.assertEqual(send(self.client, b'not json').status_code, 400)
            self.assertEqual(send(self.client, [1, 2]).status_code, 400)
            self.assertEqual(send(self.client, {'other': 1}, content_type='text/plain').status_code, 415)

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get(URL).status_code, 405)

    @override_settings(ARIA_RATE_LIMITS={'csp_report': (2, 600)})
    def test_rate_limited_per_ip(self):
        with self.assertLogs('core.csp_report', level='WARNING'):
            codes = [send(self.client, LEGACY).status_code for _ in range(3)]
        self.assertEqual(codes, [204, 204, 429])

    def test_no_session_or_cookie_is_created(self):
        response = send(self.client, LEGACY)
        self.assertEqual(response.cookies, {})


class ReportingEndpointsHeaderTests(TestCase):
    def test_pages_name_the_report_to_endpoint(self):
        response = self.client.get(reverse('core:home'))
        self.assertEqual(response['Reporting-Endpoints'], f'csp="{URL}"')
        policy = response['Content-Security-Policy']
        self.assertIn(f'report-uri {URL}', policy)
        self.assertIn('report-to csp', policy)
