"""gunicorn settings for the production image (Dockerfile CMD). Development uses runserver.

Threads, not just processes: the chatbot streams answers (server-sent events) for up to a
minute, and a sync worker would be blocked for the whole stream. Each process loads the
fastembed model (~100 MB RAM) once, so scale with threads first and processes second.
"""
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
keepalive = 5
# recycle workers now and then so a slow leak can't grow forever
max_requests = 2000
max_requests_jitter = 200
accesslog = '-'
errorlog = '-'

# The guest order link /orders/guest/<id>/<hmac>/ is a bearer secret (orders/links.py): anyone with
# it sees the order. Keep it out of the access log; the order id stays for support.
GUEST_LINK_SECRET = re.compile(r'(/orders/guest/\d+/)[^/?#\s"]+')


def redact(value):
    return GUEST_LINK_SECRET.sub(r'\g<1>[redacted]', value) if isinstance(value, str) else value


class RedactingLogger(Logger):
    """gunicorn's logger with the guest-link secret removed from the request line, path and referer."""

    def atoms(self, resp, req, environ, request_time):
        atoms = super().atoms(resp, req, environ, request_time)
        for key in ('r', 'U', 'f', '{referer}i'):
            if key in atoms:
                atoms[key] = redact(atoms[key])
        return atoms


logger_class = RedactingLogger
# Django decides https from X-Forwarded-Proto via SECURE_PROXY_SSL_HEADER (only when
# ARIA_TRUSTED_PROXY_HOPS > 0); gunicorn itself does not need to trust the proxy headers.
