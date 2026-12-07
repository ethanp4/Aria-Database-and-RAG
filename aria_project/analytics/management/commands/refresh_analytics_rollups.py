"""Rebuild the analytics daily rollups (analytics/rollups.py) for the last few days.

Run it once a day shortly after midnight (site timezone), e.g. a cron entry or an Azure
Container Apps scheduled job (docs/performance-and-scale.md, "Scheduling the rollups"):

    python manage.py refresh_analytics_rollups            # last 3 complete days (+ any gap)
    python manage.py refresh_analytics_rollups --days 35  # wider safety window
    python manage.py refresh_analytics_rollups --rebuild  # every day from the first order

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

    def handle(self, *args, days, rebuild, **options):
        if days < 1:
            raise CommandError('--days must be at least 1.')
        result = rollups.refresh(days=days, rebuild=rebuild)
        if result is None:
            self.stdout.write('Nothing to roll up (no orders, or no complete day yet).')
            return
        first, last, orders, products = result
        self.stdout.write(self.style.SUCCESS(
            f'Rolled up {first} to {last}: {orders} order rows, {products} product rows.'))
