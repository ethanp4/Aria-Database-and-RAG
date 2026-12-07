"""Seed 12 months of synthetic Aria business data (Task 9). See docs/seed-data.md.

    python manage.py seed_business --password <customer pw> --staff-password <staff pw>   # full scale
    python manage.py seed_business --scale 0.01 --password <pw> --staff-password <pw>     # quick demo
    python manage.py seed_business --reset --i-know-this-is-dev --password <pw> --staff-password <pw>
    python manage.py seed_business --verify-only                  # re-check the invariants

Customers get --password; staff and admins get --staff-password, which must differ and pass
AUTH_PASSWORD_VALIDATORS. Without --seed a random seed is used (printed, so a run can be
repeated): the default data set's usernames are then not the same for every deployment.
"""
import os
import secrets
import sys
import time
from datetime import datetime

from django.apps import apps
from django.contrib.sessions.models import Session
from django.contrib.auth.hashers import make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from accounts.management.commands.create_default_accounts import Command as CreateDefaultAccounts
from accounts.models import Account
from analytics import rollups
from core.seed.generate import Seeder
from core.seed.verify import verify
from orders.models import Order
from products.models import Product

# app tables wiped by --reset (TRUNCATE ... CASCADE also clears the promotions/products link);
# analytics = the daily rollups, derived from orders and rebuilt after seeding
RESET_APPS = ('accounts', 'products', 'orders', 'payments', 'refunds', 'core', 'analytics')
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
        parser.add_argument('--seed', type=int, default=None,
                            help='Random seed (same seed, same data). Default: a random seed, printed '
                                 '(tests use 2026).')
        parser.add_argument('--password', default=os.environ.get('SAMPLE_ACCOUNT_PASSWORD', ''),
                            help='Password for every seeded customer (default: SAMPLE_ACCOUNT_PASSWORD).')
        parser.add_argument('--staff-password', default='',
                            help='Required: password for every seeded staff and admin account. Must differ '
                                 'from --password and pass the password validators.')
        parser.add_argument('--now', default=None,
                            help='End of the 12-month window, ISO 8601 (default: now). For repeatable runs.')
        parser.add_argument('--reset', action='store_true',
                            help='Delete ALL accounts, catalogue, orders, payments, refunds and messages first. '
                                 'Requires --i-know-this-is-dev.')
        parser.add_argument('--i-know-this-is-dev', action='store_true', dest='dev_confirmed',
                            help='Confirm --reset on a development database (never on a real one).')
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
        if not opts['staff_password']:
            raise CommandError('Set --staff-password: staff and admin accounts never share the '
                               "customers' password.")
        if opts['staff_password'] == opts['password']:
            raise CommandError('--staff-password must differ from --password.')
        try:
            validate_password(opts['staff_password'])
        except ValidationError as error:
            raise CommandError('--staff-password is too weak: ' + ' '.join(error.messages))
        seed = opts['seed']
        if seed is None:
            seed = 2026 if _running_tests() else secrets.randbelow(2**31)
        self.stdout.write(f'seed: {seed} (pass --seed {seed} to repeat this data set)')
        now = timezone.now()
        if opts['now']:
            now = datetime.fromisoformat(opts['now'])
            if timezone.is_naive(now):
                raise CommandError('--now needs a time zone, e.g. 2026-12-06T15:00:00+00:00.')

        if opts['reset'] and not opts['dev_confirmed']:
            # DEBUG is on in every development setup (.env, compose, CI), so it is no guard: always ask
            raise CommandError('--reset deletes every account, order, payment and refund. '
                               'Add --i-know-this-is-dev to confirm this is a development database.')

        started = time.monotonic()
        # hashing is slow on purpose: hash once, every seeded account shares the hash
        password_hash = make_password(opts['password'])
        staff_password_hash = make_password(opts['staff_password'])
        seeder = Seeder(scale=scale, seed=seed, password_hash=password_hash,
                        staff_password_hash=staff_password_hash, now=now, log=self.stdout.write)
        # reset, seed and verify are one transaction (Postgres TRUNCATE is transactional): a
        # failure anywhere, including a failed check, leaves the database exactly as it was
        with transaction.atomic():
            if opts['reset']:
                self._reset()
            elif Order.objects.exists() or Product.objects.exists():
                raise CommandError('This database already has orders or products. Run with --reset '
                                   '--i-know-this-is-dev (development databases only) to replace them.')
            counts = seeder.run()
            self._report(counts, seeder.summary(), time.monotonic() - started)
            # check deferred foreign keys now rather than at commit, then the invariants
            with connection.cursor() as cursor:
                cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')
            self._verify()
            # the analytics tabs read whole days from the rollups: rebuild them for the new orders
            result = rollups.refresh(rebuild=True)
            self.stdout.write('analytics rollups rebuilt' + (f': {result[0]} to {result[1]}' if result else ''))
        self.stdout.write(f'committed; total time {time.monotonic() - started:.1f}s')

    def _reset(self):
        db = connection.settings_dict
        self.stdout.write(self.style.WARNING(
            f"reset: emptying database {db['NAME']!r} on {db.get('HOST') or 'localhost'}:{db.get('PORT') or 5432}"))
        tables = _tables()
        with connection.cursor() as cursor:
            cursor.execute(f'TRUNCATE {", ".join(connection.ops.quote_name(t) for t in tables)} '
                           'RESTART IDENTITY CASCADE')
            # identities restart at 1: an old session's account_id would point at a new account
            # bandit B608 false positive: a quoted model table name, no input
            cursor.execute(f'DELETE FROM {connection.ops.quote_name(Session._meta.db_table)}')  # nosec B608
        self.stdout.write(f'reset: emptied {len(tables)} tables and signed everyone out')
        # restore the .env default admin/staff logins (no-op when they are not configured)
        defaults = CreateDefaultAccounts(stdout=self.stdout, stderr=self.stderr)
        call_command(defaults)
        self._skipped_defaults = list(defaults.refused)

    def _report(self, counts, summary, seconds):
        w = self.stdout.write
        w(self.style.SUCCESS(f'Seeded in {seconds:.1f}s'))
        for key in sorted(counts):
            w(f'  {key:<28} {counts[key]:>10,}')
        w('  orders by status: ' + ', '.join(f'{k} {v:,}' for k, v in summary['orders_by_status'].items()))
        w('  refunds by status: ' + ', '.join(f'{k} {v:,}' for k, v in summary['refunds_by_status'].items()))
        w(f'  accounts in database: {Account.objects.count():,}')
        for username, role in getattr(self, '_skipped_defaults', ()):
            w(self.style.ERROR(
                f'  WARNING: default {role} account "{username}" was NOT created: its password in .env '
                f'does not pass the password validators. Set a stronger DEFAULT_{role.upper()}_PASSWORD.'))
        w('  sign in as (customers: --password / SAMPLE_ACCOUNT_PASSWORD; staff and admins: --staff-password):')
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
