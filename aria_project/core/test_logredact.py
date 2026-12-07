"""A-I1: Django's own error logging (settings LOGGING) never prints the guest order link's secret."""
from django.test import SimpleTestCase

from core.test_deploy_settings import PRODUCTION, run

SECRET = 'd' * 40
PROBE = (
    'import django, logging; django.setup()\n'
    f'path = "/orders/guest/42/{SECRET}/"\n'
    'try:\n'
    '    raise ValueError("lookup failed for " + path)\n'
    'except ValueError:\n'
    '    logging.getLogger("django.request").error("Internal Server Error: %s", path, exc_info=True,\n'
    '                                              stack_info=True)\n'
)


class SettingsLoggingRedactionTests(SimpleTestCase):
    def test_django_request_error_log_redacts_message_and_traceback(self):
        result = run(['-c', PROBE], DJANGO_SETTINGS_MODULE='aria.settings', **PRODUCTION)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Internal Server Error: /orders/guest/42/[redacted]/', result.stderr)
        self.assertIn('ValueError: lookup failed for /orders/guest/42/[redacted]/', result.stderr)
        self.assertNotIn(SECRET, result.stderr + result.stdout)

    def test_gunicorn_config_uses_the_shared_filter(self):
        import runpy

        from django.conf import settings

        from core.logredact import RedactingFilter
        conf = runpy.run_path(str(settings.BASE_DIR / 'gunicorn.conf.py'))
        self.assertIs(conf['RedactingFilter'], RedactingFilter)
