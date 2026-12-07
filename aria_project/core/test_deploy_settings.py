"""Production settings (aria/settings.py), checked in a fresh process with production-like env.

Settings are read once at import, so each case runs `manage.py` in a subprocess with its own
environment instead of override_settings.
"""
import json
import os
import subprocess  # nosec B404: runs our own manage.py with a fixed argument list
import sys
from pathlib import Path

from django.test import SimpleTestCase

PROJECT = Path(__file__).resolve().parent.parent

PRODUCTION = {
    'DJANGO_DEBUG': 'false',
    'DJANGO_SECRET_KEY': 'test-only-' + 'k3y-' * 15,
    'DJANGO_ALLOWED_HOSTS': 'aria.example.com',
    'DJANGO_CSRF_TRUSTED_ORIGINS': 'https://aria.example.com',
    'ARIA_TRUSTED_PROXY_HOPS': '1',
    'ARIA_ALLOW_FAKE_GATEWAY': 'true',
    'DATABASE_URL': 'postgresql://app:pw@ep-cool-name-123-pooler.eu-central-1.aws.neon.tech/neondb',
    'ARIA_EMAIL_BACKEND': 'smtp',
    'EMAIL_HOST': 'smtp.example.com',
}
PRINT_SETTINGS = (
    'import django, json; django.setup(); from django.conf import settings as s; '
    'db = s.DATABASES["default"]; '
    'print(json.dumps({"host": db["HOST"], "name": db["NAME"], "options": db.get("OPTIONS", {}), '
    '"max_age": db["CONN_MAX_AGE"], "health": db["CONN_HEALTH_CHECKS"], '
    '"no_ssc": db["DISABLE_SERVER_SIDE_CURSORS"], "cache": s.CACHES["default"]["BACKEND"], '
    '"proxy": s.SECURE_PROXY_SSL_HEADER, "debug": s.DEBUG, "ssl_redirect": s.SECURE_SSL_REDIRECT, '
    '"storage": s.STORAGES["staticfiles"]["BACKEND"], '
    '"max_entries": s.CACHES["default"].get("OPTIONS", {}).get("MAX_ENTRIES"), '
    '"cidrs": [str(c) for c in s.ARIA_TRUSTED_PROXY_CIDRS]}))'
)


def run(args, **env):
    base = {k: v for k, v in os.environ.items() if not k.startswith(('DJANGO_', 'ARIA_', 'DATABASE_URL'))}
    base.update(env)
    return subprocess.run([sys.executable, *args], cwd=PROJECT, env=base, capture_output=True,  # nosec B603
                          text=True, timeout=120)


class DeploySettingsTests(SimpleTestCase):
    def test_check_deploy_passes_with_production_env(self):
        result = run(['manage.py', 'check', '--deploy', '--fail-level', 'WARNING'], **PRODUCTION)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_console_email_is_flagged_for_production(self):
        env = dict(PRODUCTION, ARIA_EMAIL_BACKEND='console')
        result = run(['manage.py', 'check', '--deploy', '--fail-level', 'WARNING'], **env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('mail.E001', result.stdout + result.stderr)

    def test_django_admin_is_not_mounted_in_production(self):
        # L8: ARIA_ENABLE_DJANGO_ADMIN defaults to off
        probe = ('import django; django.setup(); from django.urls import get_resolver; '
                 'print(any(str(p.pattern) == "admin/" for p in get_resolver().url_patterns))')
        result = run(['-c', probe], DJANGO_SETTINGS_MODULE='aria.settings', **PRODUCTION)
        self.assertEqual(result.stdout.strip(), 'False', result.stderr)

    def test_secret_key_is_required_without_debug(self):
        env = dict(PRODUCTION, DJANGO_SECRET_KEY='')
        result = run(['manage.py', 'check'], **env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('DJANGO_SECRET_KEY is required', result.stderr)

    def test_development_secret_key_only_for_local_hosts(self):
        # L5: DEBUG alone no longer unlocks the public development key
        dev = {'DJANGO_DEBUG': 'true', 'ARIA_ALLOW_FAKE_GATEWAY': 'true'}
        for hosts in ('', 'localhost', 'localhost,127.0.0.1'):
            with self.subTest(hosts=hosts):
                result = run(['manage.py', 'check'], **dict(dev, DJANGO_ALLOWED_HOSTS=hosts))
                self.assertEqual(result.returncode, 0, result.stderr)
        # nosec B104: a test input that the settings must reject, not a bind address
        for hosts in ('aria.example.com', 'localhost,demo.example.com', '*', '0.0.0.0'):
            with self.subTest(hosts=hosts):
                result = run(['manage.py', 'check'], **dict(dev, DJANGO_ALLOWED_HOSTS=hosts))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('DJANGO_SECRET_KEY is required', result.stderr)
        result = run(['manage.py', 'check'], **dict(dev, DJANGO_ALLOWED_HOSTS='aria.example.com',
                                                    DJANGO_SECRET_KEY='test-only-' + 'k3y-' * 15))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_fake_gateway_needs_the_opt_in(self):
        env = dict(PRODUCTION, ARIA_ALLOW_FAKE_GATEWAY='false')
        result = run(['manage.py', 'check'], **env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('ARIA_ALLOW_FAKE_GATEWAY', result.stderr)

    def settings_for(self, **env):
        result = run(['-c', PRINT_SETTINGS], DJANGO_SETTINGS_MODULE='aria.settings', **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_neon_pooled_database_url(self):
        s = self.settings_for(**PRODUCTION)
        self.assertEqual(s['host'], 'ep-cool-name-123-pooler.eu-central-1.aws.neon.tech')
        self.assertEqual(s['name'], 'neondb')
        self.assertEqual(s['options'], {'sslmode': 'require'})  # default when the URL has none
        self.assertTrue(s['no_ssc'])  # PgBouncer transaction mode
        self.assertEqual((s['max_age'], s['health']), (60, True))
        self.assertEqual(s['cache'], 'django.core.cache.backends.db.DatabaseCache')
        self.assertEqual(s['proxy'], ['HTTP_X_FORWARDED_PROTO', 'https'])
        self.assertEqual((s['debug'], s['ssl_redirect']), (False, True))
        self.assertEqual(s['storage'], 'core.storage.ForgivingManifestStaticFilesStorage')

    def test_cache_max_entries_default_and_override(self):
        # A-M4: room for every live rate-limit and analytics key (docs/deploy.md)
        self.assertEqual(self.settings_for(**PRODUCTION)['max_entries'], 100000)
        self.assertEqual(self.settings_for(**dict(PRODUCTION, ARIA_CACHE_MAX_ENTRIES='250000'))['max_entries'],
                         250000)

    def test_trusted_proxy_cidrs_are_parsed_at_startup(self):
        # A-M5: a typo fails the deploy, not every request
        s = self.settings_for(**dict(PRODUCTION, ARIA_TRUSTED_PROXY_CIDRS='10.0.0.0/8, 2001:db8::/32'))
        self.assertEqual(s['cidrs'], ['10.0.0.0/8', '2001:db8::/32'])
        result = run(['manage.py', 'check'], **dict(PRODUCTION, ARIA_TRUSTED_PROXY_CIDRS='10.0.0.0/8,10.0.0.300/8'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('ARIA_TRUSTED_PROXY_CIDRS', result.stderr)
        self.assertIn('10.0.0.300/8', result.stderr)

    def test_direct_host_keeps_server_side_cursors_and_explicit_sslmode(self):
        url = 'postgresql://app:pw@ep-cool-name-123.eu-central-1.aws.neon.tech/neondb?sslmode=verify-full'
        s = self.settings_for(**dict(PRODUCTION, DATABASE_URL=url))
        self.assertFalse(s['no_ssc'])
        self.assertEqual(s['options'], {'sslmode': 'verify-full'})

    def test_no_proxy_header_trusted_by_default(self):
        s = self.settings_for(**dict(PRODUCTION, ARIA_TRUSTED_PROXY_HOPS='0'))
        self.assertIsNone(s['proxy'])

    def test_debug_development_defaults(self):
        s = self.settings_for(DJANGO_DEBUG='true', ARIA_ALLOW_FAKE_GATEWAY='true')
        self.assertEqual(s['cache'], 'django.core.cache.backends.locmem.LocMemCache')
        self.assertFalse(s['ssl_redirect'])
        self.assertEqual(s['storage'], 'django.contrib.staticfiles.storage.StaticFilesStorage')
