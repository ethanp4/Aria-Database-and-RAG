"""gunicorn settings for the production image (Dockerfile CMD). Development uses runserver.

Threads, not just processes: the chatbot streams answers (server-sent events) for up to a
minute, and a sync worker would be blocked for the whole stream. Each process loads the
fastembed model (~100 MB RAM) once, so scale with threads first and processes second.
"""
import os
import sys
from pathlib import Path

from gunicorn.glogging import Logger

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"   # Render sets PORT; Azure uses the target port
workers = int(os.environ.get('WEB_CONCURRENCY', '2'))
worker_class = 'gthread'
threads = int(os.environ.get('GUNICORN_THREADS', '4'))
# with gthread workers this is the worker's heartbeat timeout (the main loop keeps the worker
# alive while threads stream), not a per-request limit. A chat stream is bounded by its provider:
# Azure by ARIA_AZURE_OPENAI_DEADLINE_SECONDS (90 s wall clock); Claude only by ARIA_CLAUDE_TIMEOUT
# per socket wait and attempt (no overall deadline)
timeout = int(os.environ.get('GUNICORN_TIMEOUT', '120'))
graceful_timeout = 30
keepalive = int(os.environ.get('GUNICORN_KEEPALIVE', '5'))
# Worker recycling is off by default (0). With keep-alive on, a recycled worker's clients reconnect
# to the surviving worker and stay there, so one process (one core) ends up serving almost
# everything: the 10-minute soak dropped from ~114 to ~75 req/s, p95 0.55 s -> 3.4 s, right after
# the first recycle (docs/performance-and-scale.md, "Step-up stress and soak"). Memory stayed flat,
# and every deploy or replica restart starts fresh workers anyway. If a leak ever needs recycling,
# set GUNICORN_MAX_REQUESTS (e.g. 20000; 2000 recycled every ~30 s at peak and cost ~15 % throughput)
# together with GUNICORN_KEEPALIVE=0 so connections spread over the workers again.
max_requests = int(os.environ.get('GUNICORN_MAX_REQUESTS', '0'))
max_requests_jitter = max_requests // 10
accesslog = '-'
errorlog = '-'

# The guest order link /orders/guest/<id>/<hmac>/ is a bearer secret (orders/links.py): anyone with
# it sees the order. Keep it out of the access log and the error log; the order id stays for support.
# The redaction lives in core/logredact.py so Django's own LOGGING (settings) uses the same filter.
_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:  # the config may load before /app is on sys.path
    sys.path.insert(0, _HERE)
from core.logredact import RedactingFilter, redact  # noqa: E402


class RedactingLogger(Logger):
    """gunicorn's logger with the guest-link secret removed from the access log (request line,
    path, referer) and from the error log (RedactingFilter)."""

    def setup(self, cfg):
        super().setup(cfg)
        for handler in self.error_log.handlers:
            if not any(isinstance(f, RedactingFilter) for f in handler.filters):
                handler.addFilter(RedactingFilter())  # on handlers: also covers records from children

    def atoms(self, resp, req, environ, request_time):
        atoms = super().atoms(resp, req, environ, request_time)
        for key in ('r', 'U', 'f', '{referer}i'):
            if key in atoms:
                atoms[key] = redact(atoms[key])
        return atoms


logger_class = RedactingLogger
# Django decides https from X-Forwarded-Proto via SECURE_PROXY_SSL_HEADER (only when
# ARIA_TRUSTED_PROXY_HOPS > 0); gunicorn itself does not need to trust the proxy headers.
