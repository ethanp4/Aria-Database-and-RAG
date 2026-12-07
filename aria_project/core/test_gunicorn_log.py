"""L1: the gunicorn access log never contains the guest order link's secret."""
import runpy
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from django.conf import settings
from django.test import SimpleTestCase

CONF = Path(settings.BASE_DIR) / 'gunicorn.conf.py'


class GunicornAccessLogRedactionTests(SimpleTestCase):
    def test_guest_link_secret_is_redacted_from_request_line_path_and_referer(self):
        conf = runpy.run_path(str(CONF))
        logger = conf['RedactingLogger'](SimpleNamespace(**{
            'errorlog': '-', 'loglevel': 'info', 'accesslog': None, 'syslog': False,
            'logconfig': None, 'logconfig_dict': {}, 'logconfig_json': None,
            'capture_output': False, 'disable_redirect_access_to_syslog': False,
            'user': 0, 'group': 0, 'umask': 0, 'access_log_format': '', 'statsd_host': None,
        }))
        secret = 'a' * 40
        path = f'/orders/guest/123/{secret}/'
        environ = {'REQUEST_METHOD': 'GET', 'RAW_URI': path + '?x=1', 'SERVER_PROTOCOL': 'HTTP/1.1',
                   'PATH_INFO': path, 'QUERY_STRING': 'x=1', 'HTTP_REFERER': 'https://aria.example' + path}
        resp = SimpleNamespace(status='200 OK', sent=10, headers=[])
        atoms = logger.atoms(resp, SimpleNamespace(headers=[('REFERER', 'https://aria.example' + path)]),
                             environ, timedelta(seconds=1))
        for key in ('r', 'U', 'f', '{referer}i'):
            self.assertNotIn(secret, atoms[key], key)
            self.assertIn('/orders/guest/123/[redacted]', atoms[key], key)
        self.assertEqual(conf['redact']('/cart/'), '/cart/')
