"""Rebuild the analytics daily rollups (analytics/rollups.py) for the last few days.

Run it once a day shortly after midnight (site timezone), e.g. a cron entry or an Azure
Container Apps scheduled job (docs/performance-and-scale.md, "Scheduling the rollups"):

    python manage.py refresh_analytics_rollups            # last 3 complete days (+ any gap)
    python manage.py refresh_analytics_rollups --days 35  # wider safety window
    python manage.py refresh_analytics_rollups --rebuild  # every day from the first order

After refreshing it warms the cached figures of every admin analytics tab for the default
filters, so the first admin visit is fast. `--warm-only` just warms; `--no-warm` skips it.

Idempotent: rerunning it gives the same rows. Use the direct (non-pooled) database host, like
migrations: it runs one transaction that may take a while on a full rebuild.
"""
from django.core.management.base import BaseCommand, CommandError

from analytics import rollups


class Command(BaseCommand):
    help = 'Recompute the analytics daily rollups for the last N complete days (or all with --rebuild).'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=3,
                            help='complete days to recompute, ending yesterday (default 3)')
        parser.add_argument('--rebuild', action='store_true',
                            help='delete and rebuild every day from the first order')
        parser.add_argument('--no-warm', action='store_true',
                            help="don't rebuild the analytics tab caches afterwards")
        parser.add_argument('--warm-only', action='store_true',
                            help='only rebuild the analytics tab caches (no rollup refresh)')

    def handle(self, *args, days, rebuild, no_warm, warm_only, **options):
        if days < 1:
            raise CommandError('--days must be at least 1.')
        if no_warm and warm_only:
            raise CommandError('--no-warm and --warm-only exclude each other.')
        if not warm_only:
            self._refresh(days, rebuild)
        if not no_warm:
            from analytics.views import warm_default_tabs
            timings = warm_default_tabs()
            self.stdout.write('Warmed analytics tabs (default filters): '
                              + ', '.join(f'{tab} {seconds:.1f}s' for tab, seconds in timings))

    def _refresh(self, days, rebuild):
        result = rollups.refresh(days=days, rebuild=rebuild)
        if result is None:
            self.stdout.write('Nothing to roll up (no orders, or no complete day yet).')
            return
        first, last, orders, products, shipping, customers, statuses = result
        self.stdout.write(self.style.SUCCESS(
            f'Rolled up {first} to {last}: {orders} order rows, {products} product rows, '
            f'{shipping} shipping rows, {customers} customer rows, {statuses} status rows '
            f'(statuses re-counted for the last {rollups.STATUS_RECHECK_DAYS} days).'))
