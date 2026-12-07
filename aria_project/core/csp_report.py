"""CSP violation reports (security review: "CSP has no report-uri/report-to").

Browsers POST a report to settings.ARIA_CSP_REPORT_PATH when the policy (settings.SECURE_CSP)
blocks something: `report-uri` sends {"csp-report": {...}} (application/csp-report), the
Reporting API (`report-to csp`, endpoint named in the Reporting-Endpoints header) sends a JSON
list of {"type": "csp-violation", "body": {...}} (application/reports+json).

The endpoint is public and unauthenticated by nature, so it is kept narrow:
- POST only, JSON report content types only, at most MAX_BODY_BYTES read (413 beyond that);
- rate limited per client IP (core/ratelimit.py scope 'csp_report'; 429);
- CSRF exempt, because browsers send reports without a token or cookies; the view writes nothing
  (no session, no database) and only logs;
- logs one WARNING line per report (at most MAX_REPORTS_PER_REQUEST): directive, blocked URL and
  page, each reduced to scheme://host/path (no query string, fragment or script sample), with
  the guest order link secret redacted. The request body itself is never stored or logged.
"""
import json
import logging
from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .logredact import redact
from .ratelimit import hit as rate_limit_hit

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 16 * 1024
MAX_REPORTS_PER_REQUEST = 5
MAX_FIELD_CHARS = 200
CONTENT_TYPES = ('application/csp-report', 'application/reports+json', 'application/json')
# keywords a browser reports instead of a URL ("inline", "eval", ...)
_KEYWORDS = {'inline', 'eval', 'self', 'data', 'blob', 'wasm-eval', 'trusted-types-policy', 'trusted-types-sink'}


def _clean_url(value):
    """scheme://host/path of a reported URL (or a keyword such as "inline"), shortened, redacted."""
    text = str(value or '').strip()
    if not text:
        return '-'
    if text in _KEYWORDS:
        return text
    try:
        parts = urlsplit(text)
        host = parts.hostname or ''  # never user:password@
        port = f':{parts.port}' if parts.port else ''
    except ValueError:
        return '-'
    if parts.scheme and host:
        text = f'{parts.scheme}://{host}{port}{parts.path}'
    elif parts.scheme:
        text = parts.scheme + ':'  # data:, blob: ... without their (possibly large) content
    else:
        text = parts.path or '-'
    text = ''.join(ch for ch in text if ch.isprintable())
    return redact(text)[:MAX_FIELD_CHARS]


def _clean_word(value):
    text = ''.join(ch for ch in str(value or '-') if ch.isalnum() or ch in '-_')
    return text[:60] or '-'


def _summaries(payload):
    """(directive, blocked, page, disposition) for each report in either format."""
    if isinstance(payload, dict) and isinstance(payload.get('csp-report'), dict):
        body = payload['csp-report']
        return [(body.get('effective-directive') or body.get('violated-directive'),
                 body.get('blocked-uri'), body.get('document-uri'), body.get('disposition') or 'enforce')]
    if isinstance(payload, list):
        found = []
        for item in payload:
            if isinstance(item, dict) and item.get('type') == 'csp-violation' and isinstance(item.get('body'), dict):
                body = item['body']
                found.append((body.get('effectiveDirective'), body.get('blockedURL'),
                              body.get('documentURL') or item.get('url'), body.get('disposition') or 'enforce'))
        return found
    return []


@csrf_exempt  # browsers send reports without a CSRF token; this view only logs
@require_POST
def csp_report_view(request):
    if not rate_limit_hit(request, 'csp_report'):
        return HttpResponse(status=429)
    content_type = (request.content_type or '').lower()
    if content_type not in CONTENT_TYPES:
        return HttpResponse(status=415)
    try:
        declared = int(request.META.get('CONTENT_LENGTH') or 0)
    except ValueError:
        declared = 0
    if declared > MAX_BODY_BYTES:
        return HttpResponse(status=413)
    body = request.read(MAX_BODY_BYTES + 1)
    if len(body) > MAX_BODY_BYTES:
        return HttpResponse(status=413)
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, ValueError):
        return HttpResponse(status=400)
    reports = _summaries(payload)
    if not reports:
        return HttpResponse(status=400)
    for directive, blocked, page, disposition in reports[:MAX_REPORTS_PER_REQUEST]:
        logger.warning('CSP violation (%s): %s blocked %s on %s', _clean_word(disposition),
                       _clean_word(directive), _clean_url(blocked), _clean_url(page))
    return HttpResponse(status=204)


class ReportingEndpointsMiddleware:
    """Names the `csp` reporting endpoint (the CSP report-to directive) on every response that
    carries a Content-Security-Policy header."""

    def __init__(self, get_response):
        self.get_response = get_response
        self.value = f'csp="{settings.ARIA_CSP_REPORT_PATH}"'

    def __call__(self, request):
        response = self.get_response(request)
        if 'Content-Security-Policy' in response and 'Reporting-Endpoints' not in response:
            response['Reporting-Endpoints'] = self.value
        return response
