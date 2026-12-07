"""L1: the gunicorn access log never contains the guest order link's secret."""
import logging
import runpy
import sys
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


class GunicornErrorLogRedactionTests(SimpleTestCase):
    def test_filter_redacts_message_args_and_traceback_text(self):
        conf = runpy.run_path(str(CONF))
        secret = 'b' * 40
        path = f'/orders/guest/9/{secret}/'
        record = logging.LogRecord('gunicorn.error', logging.ERROR, __file__, 1,
                                   'timeout on %s for %s', (f'GET {path}', 7), None)
        record.exc_text = f'Traceback ... {path}'

        self.assertTrue(conf['RedactingFilter']().filter(record))

        text = record.getMessage() + record.exc_text
        self.assertNotIn(secret, text)
        self.assertIn('/orders/guest/9/[redacted]', record.getMessage())
        self.assertIn('/orders/guest/9/[redacted]', record.exc_text)
        self.assertIn('for 7', record.getMessage())

    def test_filter_redacts_a_traceback_rendered_later_from_exc_info(self):
        conf = runpy.run_path(str(CONF))
        secret = 'c' * 40
        path = f'/orders/guest/5/{secret}/'
        try:
            raise RuntimeError(f'bad request {path}')
        except RuntimeError:
            exc_info = sys.exc_info()
        record = logging.LogRecord('gunicorn.error', logging.ERROR, __file__, 1, 'boom', None, exc_info)
        self.assertIsNone(record.exc_text)

        self.assertTrue(conf['RedactingFilter']().filter(record))

        output = logging.Formatter().format(record)
        self.assertNotIn(secret, output)
        self.assertIn('/orders/guest/5/[redacted]', output)
        self.assertIn('RuntimeError', output)

    def test_filter_leaves_other_records_alone_and_handles_dict_args(self):
        conf = runpy.run_path(str(CONF))
        record = logging.LogRecord('gunicorn.error', logging.INFO, __file__, 1, 'Booting %(n)s', ({'n': 3},), None)
        self.assertTrue(conf['RedactingFilter']().filter(record))
        self.assertEqual(record.getMessage(), 'Booting 3')

    def test_logger_attaches_the_filter_to_the_error_log(self):
        conf = runpy.run_path(str(CONF))
        logger = conf['RedactingLogger'](SimpleNamespace(**{
            'errorlog': '-', 'loglevel': 'info', 'accesslog': None, 'syslog': False,
            'logconfig': None, 'logconfig_dict': {}, 'logconfig_json': None,
            'capture_output': False, 'disable_redirect_access_to_syslog': False,
            'user': 0, 'group': 0, 'umask': 0, 'access_log_format': '', 'statsd_host': None,
        }))
        self.assertTrue(any(isinstance(f, conf['RedactingFilter'])
                            for h in logger.error_log.handlers for f in h.filters))
