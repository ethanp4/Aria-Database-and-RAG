"""Back-office idle timeout (security review: staff/admin idle session timeout).

Staff and admin sessions end after settings.ARIA_BACKOFFICE_IDLE_MINUTES (default 30) without a
request. The check runs on every request and reads the role from the database (current_account),
so a role change applies at once. Customers and guests keep Django's default session length.

The session stores the time of the last request (SEEN_KEY). To avoid a session write on every
request it is refreshed at most once a minute; the session's own expiry (database row and cookie)
is set to the limit plus that minute, so it never ends before this check does.
"""
import time

from django.conf import settings
from django.contrib import messages

from .models import ROLE_ADMIN, ROLE_STAFF
from .permissions import current_account

SEEN_KEY = 'backoffice_seen'
REFRESH_SECONDS = 60
BACKOFFICE_ROLES = (ROLE_STAFF, ROLE_ADMIN)


def idle_limit_seconds():
    return settings.ARIA_BACKOFFICE_IDLE_MINUTES * 60


def start_clock(request):
    """Called at sign-in: a back-office session starts its idle clock now."""
    request.session[SEEN_KEY] = int(time.time())
    request.session.set_expiry(idle_limit_seconds() + REFRESH_SECONDS)


class BackOfficeIdleTimeoutMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.session.get('account_id'):
            self._check(request)
        return self.get_response(request)

    def _check(self, request):
        account = current_account(request)
        if account is None:
            return
        if account.account_type not in BACKOFFICE_ROLES:
            if SEEN_KEY in request.session:
                # demoted since the stamp was set: back to the default session length
                del request.session[SEEN_KEY]
                request.session.set_expiry(None)
            return
        now = int(time.time())
        seen = request.session.get(SEEN_KEY)
        limit = idle_limit_seconds()
        if isinstance(seen, int) and now - seen > limit:
            request.session.flush()
            request._aria_account = None  # this request continues signed out
            request.aria_session_expired = True  # APIs that serve guests too still answer 401 (chatbot)
            minutes = settings.ARIA_BACKOFFICE_IDLE_MINUTES
            messages.info(request, f'You were signed out after {minutes} minutes without activity. '
                                   'Please sign in again.')
        elif not isinstance(seen, int) or now - seen >= REFRESH_SECONDS:
            request.session[SEEN_KEY] = now
            request.session.set_expiry(limit + REFRESH_SECONDS)
