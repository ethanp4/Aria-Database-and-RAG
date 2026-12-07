"""gunicorn settings for the production image (Dockerfile CMD). Development uses runserver.

Threads, not just processes: the chatbot streams answers (server-sent events) for up to a
minute, and a sync worker would be blocked for the whole stream. Each process loads the
fastembed model (~100 MB RAM) once, so scale with threads first and processes second.
"""
import logging
import os
import re

from gunicorn.glogging import Logger

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"   # Render sets PORT; Azure uses the target port
workers = int(os.environ.get('WEB_CONCURRENCY', '2'))
worker_class = 'gthread'
threads = int(os.environ.get('GUNICORN_THREADS', '4'))
# a request may run this long before the worker is restarted (a chat stream is capped at ~60 s
# per model attempt, see ARIA_CLAUDE_TIMEOUT)
timeout = int(os.environ.get('GUNICORN_TIMEOUT', '120'))
graceful_timeout = 30
keepalive = int(os.environ.get('GUNICORN_KEEPALIVE', '5'))
# Recycle workers now and then so a slow leak can't grow forever. Each restart re-imports Django
# and starts with cold caches; at 2000 a worker restarted every ~20-40 s under peak load and the
# 2-vCPU load test saturated at ~88 req/s (p95 1.7 s). At 20000 the same test served the full
# ~102 req/s at p95 0.44 s (docs/performance-and-scale.md, "Tuning"). Still a restart every few
# minutes at peak, hours when quiet.
max_requests = int(os.environ.get('GUNICORN_MAX_REQUESTS', '20000'))
max_requests_jitter = max_requests // 10
accesslog = '-'
errorlog = '-'

# The guest order link /orders/guest/<id>/<hmac>/ is a bearer secret (orders/links.py): anyone with
# it sees the order. Keep it out of the access log; the order id stays for support.
GUEST_LINK_SECRET = re.compile(r'(/orders/guest/\d+/)[^/?#\s"]+')


def redact(value):
    return GUEST_LINK_SECRET.sub(r'\g<1>[redacted]', value) if isinstance(value, str) else value


class RedactingFilter(logging.Filter):
    """Removes the guest-link secret from error-log records (a worker timeout or traceback can
    quote the request line), in the message and in its %-format arguments."""

    def filter(self, record):
        record.msg = redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(redact(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: redact(arg) for key, arg in record.args.items()}
        if record.exc_info and not record.exc_text:
            # Formatter.format renders the traceback after filters run; render it now so it is redacted
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        return True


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
