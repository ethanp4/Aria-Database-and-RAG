"""Small fixed-window rate limiter on Django's cache (locmem by default; no new dependency).

Counts attempts per client IP and per session. Use it for public forms that can be abused
(guest order lookup, guest contact form). With several app instances the cache must be shared:
production uses Django's DatabaseCache (settings ARIA_CACHE_BACKEND, docs/deploy.md), so every
instance counts against the same table.

Client IP: REMOTE_ADDR by default. Behind a reverse proxy (Azure Container Apps, Render) set
ARIA_TRUSTED_PROXY_HOPS to the number of proxies that append to X-Forwarded-For; the client is
then the entry the outermost trusted proxy appended (counted from the right, so entries a client
prepends are ignored). ARIA_TRUSTED_PROXY_CIDRS optionally restricts this to requests whose
REMOTE_ADDR is one of those proxies.
"""
import ipaddress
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


def _valid_ip(value):
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def _from_trusted_proxy(remote_addr):
    cidrs = getattr(settings, 'ARIA_TRUSTED_PROXY_CIDRS', [])
    if not cidrs:
        return True  # the platform guarantees every request arrives through its proxy
    address = _valid_ip(remote_addr)
    if address is None:
        return False
    address = ipaddress.ip_address(address)
    return any(address in ipaddress.ip_network(cidr, strict=False) for cidr in cidrs)


def client_ip(request):
    """The client's IP for rate limiting (see the module docstring for the proxy rules)."""
    remote = request.META.get('REMOTE_ADDR', '') or 'unknown'
    hops = getattr(settings, 'ARIA_TRUSTED_PROXY_HOPS', 0)
    if hops <= 0 or not _from_trusted_proxy(remote):
        # X-Forwarded-For is client controlled unless a trusted proxy sets it
        return remote
    forwarded = [part for part in request.META.get('HTTP_X_FORWARDED_FOR', '').split(',') if part.strip()]
    if len(forwarded) < hops:
        return remote  # misconfigured hop count or a request that skipped the proxy: be conservative
    return _valid_ip(forwarded[-hops]) or remote


def _keys(request, scope, window):
    bucket = int(time.time() // window)
    keys = [f'rl:{scope}:ip:{client_ip(request)}:{bucket}']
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
