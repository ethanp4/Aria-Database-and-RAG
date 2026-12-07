"""Seed 12 months of synthetic Aria business data (Task 9). See docs/seed-data.md.

    python manage.py seed_business --password <dev pw>            # full scale (~120k orders)
    python manage.py seed_business --scale 0.01 --password <pw>   # quick demo
    python manage.py seed_business --reset --password <pw>        # wipe business data first (dev only)
    python manage.py seed_business --verify-only                  # re-check the invariants
"""
import os
import sys
import time
from datetime import datetime

from django.apps import apps
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from accounts.models import Account
from core.seed.generate import Seeder
from core.seed.verify import verify
from orders.models import Order
from products.models import Product

# app tables wiped by --reset (TRUNCATE ... CASCADE also clears the promotions/products link)
RESET_APPS = ('accounts', 'products', 'orders', 'payments', 'refunds', 'core')
TEST_MAX_SCALE = 0.01


def _tables():
    return sorted({m._meta.db_table for label in RESET_APPS
                   for m in apps.get_app_config(label).get_models()})


def _running_tests():
    return sys.argv[1:2] == ['test'] or connection.settings_dict['NAME'].startswith('test_')


class Command(BaseCommand):
    help = ('Seed 12 months of synthetic business data: staff, customers, ~150 products, orders, '
            'payments, refunds, promotions and support messages. Development data only.')

    def add_arguments(self, parser):
        parser.add_argument('--scale', type=float, default=1.0,
                            help='Fraction of the full scenario (1.0 = 60k customers, 120k orders).')
        parser.add_argument('--seed', type=int, default=2026, help='Random seed (same seed, same data).')
        parser.add_argument('--password', default=os.environ.get('SAMPLE_ACCOUNT_PASSWORD', ''),
                            help='Password for every seeded account (default: SAMPLE_ACCOUNT_PASSWORD).')
        parser.add_argument('--now', default=None,
                            help='End of the 12-month window, ISO 8601 (default: now). For repeatable runs.')
        parser.add_argument('--reset', action='store_true',
                            help='Delete ALL accounts, catalogue, orders, payments, refunds and messages first. '
                                 'Only when DEBUG is on or with --i-know-this-is-dev.')
        parser.add_argument('--i-know-this-is-dev', action='store_true', dest='dev_confirmed',
                            help='Allow --reset when DEBUG is off (never on a real database).')
        parser.add_argument('--verify-only', action='store_true', help='Only check the invariants.')

    def handle(self, *args, **opts):
        if opts['verify_only']:
            self._verify()
            return
        scale = opts['scale']
        if not 0 < scale <= 2:
            raise CommandError('--scale must be between 0 and 2.')
        if _running_tests() and scale > TEST_MAX_SCALE:
            raise CommandError(f'Refusing --scale {scale} in tests; use {TEST_MAX_SCALE} or less.')
        if not opts['password']:
            raise CommandError('Set --password or SAMPLE_ACCOUNT_PASSWORD (development password).')
        now = timezone.now()
        if opts['now']:
            now = datetime.fromisoformat(opts['now'])
            if timezone.is_naive(now):
                raise CommandError('--now needs a time zone, e.g. 2026-12-06T15:00:00+00:00.')

        if opts['reset']:
            if not (settings.DEBUG or opts['dev_confirmed']):
                raise CommandError('--reset deletes every account and order. It only runs with DEBUG on, '
                                   'or with --i-know-this-is-dev on a development database.')
            self._reset()
        elif Order.objects.exists() or Product.objects.exists():
            raise CommandError('This database already has orders or products. Run with --reset '
                               '(development databases only) to replace them.')

        started = time.monotonic()
        # hashing is slow on purpose: hash once, every seeded account shares the hash
        password_hash = make_password(opts['password'])
        seeder = Seeder(scale=scale, seed=opts['seed'], password_hash=password_hash, now=now,
                        log=self.stdout.write)
        with transaction.atomic():
            counts = seeder.run()
        seeded = time.monotonic() - started
        self._report(counts, seeder.summary(), seeded)
        self._verify()
        self.stdout.write(f'total time {time.monotonic() - started:.1f}s')

    def _reset(self):
        tables = _tables()
        with connection.cursor() as cursor:
            cursor.execute(f'TRUNCATE {", ".join(connection.ops.quote_name(t) for t in tables)} '
                           'RESTART IDENTITY CASCADE')
        self.stdout.write(f'reset: emptied {len(tables)} tables')
        # restore the .env default admin/staff logins (no-op when they are not configured)
        call_command('create_default_accounts', stdout=self.stdout)

    def _report(self, counts, summary, seconds):
        w = self.stdout.write
        w(self.style.SUCCESS(f'Seeded in {seconds:.1f}s'))
        for key in sorted(counts):
            w(f'  {key:<28} {counts[key]:>10,}')
        w('  orders by status: ' + ', '.join(f'{k} {v:,}' for k, v in summary['orders_by_status'].items()))
        w('  refunds by status: ' + ', '.join(f'{k} {v:,}' for k, v in summary['refunds_by_status'].items()))
        w(f'  accounts in database: {Account.objects.count():,}')
        w('  sign in as (password from --password / SAMPLE_ACCOUNT_PASSWORD):')
        for role, username in sorted(summary['sample_logins'].items()):
            w(f'    {role:<26} {username}')

    def _verify(self):
        started = time.monotonic()
        # freshly bulk-loaded tables have no statistics yet: without them the planner picks
        # nested loops and the aggregate checks take minutes instead of seconds
        with connection.cursor() as cursor:
            cursor.execute(f'ANALYZE {", ".join(connection.ops.quote_name(t) for t in _tables())}')
        failures = verify()
        if failures:
            detail = ', '.join(f'{name} ({n} rows)' for name, n in failures)
            raise CommandError(f'verify FAILED: {detail}')
        self.stdout.write(self.style.SUCCESS(
            f'verify: all checks passed ({time.monotonic() - started:.1f}s)'))
