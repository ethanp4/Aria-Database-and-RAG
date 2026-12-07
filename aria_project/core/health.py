"""Health endpoint for the container platform (Azure Container Apps / Render probes).

GET /healthz runs `SELECT 1` on the default database: 200 {"status": "ok"} or 503. No auth,
no session, no details beyond ok/unavailable. HealthCheckMiddleware sits first in MIDDLEWARE
so probes that call the container by IP over plain HTTP are answered before ALLOWED_HOSTS
validation and the HTTPS redirect; the response doesn't depend on the Host header.

Probe secret (security review): with ARIA_HEALTHZ_TOKEN set, only a request that sends it in the
X-Aria-Healthz-Token header gets the database check (200 ok / 503). Any other request gets
200 {"status": "ok"} without touching the database, so the public endpoint neither confirms that
the database is reachable nor wakes Neon. Unset (default): every request runs the check.

Cost note (docs/deploy.md): every call wakes a scaled-to-zero Neon compute, so point frequent
liveness probes at the TCP port and use /healthz for startup/readiness checks.
"""
import hmac
import logging

from django.conf import settings
from django.db import DatabaseError, connection
from django.http import HttpResponseNotAllowed, JsonResponse
from django.urls import reverse
from django.utils.cache import add_never_cache_headers

logger = logging.getLogger(__name__)


def _database_ok():
    with connection.cursor() as cursor:
        cursor.execute('SELECT 1')
        cursor.fetchone()


TOKEN_HEADER = 'HTTP_X_ARIA_HEALTHZ_TOKEN'


def _probe_allowed(request):
    token = settings.ARIA_HEALTHZ_TOKEN
    if not token:
        return True
    sent = request.META.get(TOKEN_HEADER, '')
    return hmac.compare_digest(sent.encode(), token.encode())


def healthz_view(request):
    if request.method not in ('GET', 'HEAD'):
        return HttpResponseNotAllowed(['GET', 'HEAD'])
    if not _probe_allowed(request):
        response = JsonResponse({'status': 'ok'})
        add_never_cache_headers(response)
        return response
    try:
        _database_ok()
        status, body = 200, {'status': 'ok', 'database': 'ok'}
    except DatabaseError as exc:
        # class name only: connection errors can carry host names or credentials
        logger.error('healthz: database unavailable (%s)', type(exc).__name__)
        status, body = 503, {'status': 'unavailable', 'database': 'unavailable'}
    response = JsonResponse(body, status=status)
    add_never_cache_headers(response)
    return response


class HealthCheckMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        self.path = None

    def __call__(self, request):
        if self.path is None:
            self.path = reverse('core:healthz')
        if request.path == self.path:
            return healthz_view(request)
        return self.get_response(request)
