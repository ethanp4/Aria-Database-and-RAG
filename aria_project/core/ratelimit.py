"""Small fixed-window rate limiter on Django's cache (locmem by default; no new dependency).

Counts attempts per client IP and per session. Use it for public forms that can be abused
(guest order lookup, guest contact form). With several app instances, configure a shared
cache (e.g. Redis) or each instance counts on its own.
"""
import time

from django.conf import settings
from django.core.cache import cache

# scope -> (attempts allowed, window in seconds); override with settings.ARIA_RATE_LIMITS
DEFAULT_LIMITS = {
    'orders_lookup': (10, 15 * 60),
    'contact_guest': (5, 60 * 60),
    # Ask Aria shopping assistant (public catalogue questions): per session and per IP
    'assistant': (40, 10 * 60),
}


def _limit(scope):
    return getattr(settings, 'ARIA_RATE_LIMITS', {}).get(scope, DEFAULT_LIMITS[scope])


def _client_ip(request):
    # REMOTE_ADDR only: X-Forwarded-For is client controlled unless a trusted proxy sets it
    return request.META.get('REMOTE_ADDR', '') or 'unknown'


def _keys(request, scope, window):
    bucket = int(time.time() // window)
    keys = [f'rl:{scope}:ip:{_client_ip(request)}:{bucket}']
    session_key = getattr(request, 'session', None) and request.session.session_key
    if session_key:
        keys.append(f'rl:{scope}:s:{session_key}:{bucket}')
    return keys


def is_limited(request, scope):
    """True if this client already used up its attempts for scope (does not count one)."""
    allowed, window = _limit(scope)
    return any((cache.get(key) or 0) >= allowed for key in _keys(request, scope, window))


def hit(request, scope):
    """Count one attempt. Returns False when the client is over the limit."""
    allowed, window = _limit(scope)
    over = False
    for key in _keys(request, scope, window):
        cache.add(key, 0, timeout=window + 1)
        try:
            count = cache.incr(key)
        except ValueError:  # expired between add and incr
            cache.set(key, 1, timeout=window + 1)
            count = 1
        over = over or count > allowed
    return not over
