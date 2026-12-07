"""Close orders stuck in PENDING_PAYMENT (orders/sweep.py).

Run it as a scheduled job every 15 minutes (docs/deploy.md, "Scheduled jobs"):

    python manage.py sweep_pending_payments --older-than 30m
    python manage.py sweep_pending_payments --older-than 2h --dry-run   # list, change nothing

For each order older than the cutoff that is still PENDING_PAYMENT it voids any authorization it
can find, marks the order PAYMENT_FAILED and writes an OrderEvent. CONFIRMED orders are never
touched. Idempotent: rerunning it changes nothing more. Exits 0 even when a void failed (those
payments are VOID_FAILED and listed on the admin Payment follow-ups page).
"""
import re
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError

from orders.sweep import MIN_AGE, stuck_order_ids, sweep_pending_payments

_UNITS = {'s': 'seconds', 'm': 'minutes', 'h': 'hours', 'd': 'days'}


def parse_age(value):
    match = re.fullmatch(r'\s*(\d+)\s*([smhd])\s*', value or '')
    if not match:
        raise CommandError(f'--older-than must look like 30m, 2h or 1d (got {value!r}).')
    age = timedelta(**{_UNITS[match.group(2)]: int(match.group(1))})
    if age < MIN_AGE:
        raise CommandError(f'--older-than must be at least {int(MIN_AGE.total_seconds() // 60)}m: '
                           'a younger order may still be in checkout.')
    return age


class Command(BaseCommand):
    help = 'Void authorizations and fail orders stuck in PENDING_PAYMENT longer than --older-than.'

    def add_arguments(self, parser):
        parser.add_argument('--older-than', default='30m',
                            help='age of a pending order before it is swept, e.g. 30m, 2h (default 30m, minimum 5m)')
        parser.add_argument('--limit', type=int, default=500,
                            help='most orders to sweep in one run (default 500)')
        parser.add_argument('--dry-run', action='store_true', help='list the orders, change nothing')

    def handle(self, *args, older_than, limit, dry_run, **options):
        age = parse_age(older_than)
        if limit < 1:
            raise CommandError('--limit must be at least 1.')
        if dry_run:
            ids = stuck_order_ids(age, limit=limit)
            self.stdout.write(f'{len(ids)} order(s) pending payment for longer than {older_than}'
                              + (': ' + ', '.join(f'AR-{i:06d}' for i in ids) if ids else '.'))
            return
        result = sweep_pending_payments(age, limit=limit)
        self.stdout.write(
            f'Closed {len(result.closed)} order(s) stuck in PENDING_PAYMENT; '
            f'{result.voided} authorization(s) released, {result.void_failed} void(s) failed, '
            f'{result.skipped} skipped.'
        )
        if result.void_failed:
            self.stderr.write('Some authorizations could not be released: see Payment follow-ups (admin).')
