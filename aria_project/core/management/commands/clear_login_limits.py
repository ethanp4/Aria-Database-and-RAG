"""Unlock sign-ins that the rate limiter has locked (core/ratelimit.py, docs/deploy.md).

    python manage.py clear_login_limits --username alice     # one username, from every IP
    python manage.py clear_login_limits --ip 203.0.113.9     # one IP, for every username
    python manage.py clear_login_limits --username alice --ip 203.0.113.9
    python manage.py clear_login_limits --all                # everyone (e.g. after a wrong proxy setting)
"""
from django.core.management.base import BaseCommand, CommandError

from core.ratelimit import clear_login_limits


class Command(BaseCommand):
    help = 'Clear the sign-in rate limits for a username, an IP address, or everyone.'

    def add_arguments(self, parser):
        parser.add_argument('--username', help='Unlock this username (all IPs, the app and /admin/ sign-in).')
        parser.add_argument('--ip', help='Unlock this client IP address (all usernames).')
        parser.add_argument('--all', action='store_true', help='Unlock everyone.')

    def handle(self, *args, username=None, ip=None, all=False, **options):
        if all and (username or ip):
            raise CommandError('Use --all on its own, or --username / --ip.')
        if not (all or username or ip):
            raise CommandError('Give --username, --ip or --all.')
        done = clear_login_limits(None if all else username, None if all else ip)
        self.stdout.write(f'Cleared {done}.')
