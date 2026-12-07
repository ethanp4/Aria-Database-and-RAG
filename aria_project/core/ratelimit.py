"""Small fixed-window rate limiter on Django's cache (locmem by default; no new dependency).

Counts attempts per client IP and per session, plus optional extra identities (a username, an
account id) passed as `extra=[(kind, value), ...]`; `client=False` counts only the extras. Use it
for anything that can be abused or is expensive (sign-in, registration, guest order lookup,
contact form, chatbot). Extra identity values are hashed into the key (any text is safe).
With several app instances the cache must be shared: production uses Django's DatabaseCache
(settings ARIA_CACHE_BACKEND, docs/deploy.md), so every instance counts against the same table.

Client IP: REMOTE_ADDR by default. Behind a reverse proxy (Azure Container Apps, Render) set
ARIA_TRUSTED_PROXY_HOPS to the number of proxies that append to X-Forwarded-For; the client is
then the entry the outermost trusted proxy appended (counted from the right, so entries a client
prepends are ignored). ARIA_TRUSTED_PROXY_CIDRS optionally restricts this to requests whose
REMOTE_ADDR is one of those proxies.
"""
import functools
import hashlib
import ipaddress
import secrets
import time

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse

# scope -> (attempts allowed, window in seconds); override with settings.ARIA_RATE_LIMITS
DEFAULT_LIMITS = {
    'orders_lookup': (10, 15 * 60),
    'contact_guest': (5, 60 * 60),
    # signed-in contact messages, per account
    'contact': (10, 60 * 60),
    # Ask Aria shopping assistant (public catalogue questions): per session and per IP
    'assistant': (40, 10 * 60),
    # failed sign-ins, per IP and per typed (lowercased) username; only failures count
    'login': (10, 15 * 60),
    # registration attempts per IP
    'register': (10, 60 * 60),
    # policy chatbot questions, per account and per IP
    'chat': (20, 10 * 60),
    # policy chatbot questions per account per (UTC) day; the cap is settings.ARIA_CHAT_DAILY_LIMIT
    'chat_daily': lambda: (settings.ARIA_CHAT_DAILY_LIMIT, 24 * 60 * 60),
}


def _limit(scope):
    limit = getattr(settings, 'ARIA_RATE_LIMITS', {}).get(scope, DEFAULT_LIMITS[scope])
    return limit() if callable(limit) else limit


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


def _digest(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:32]


def _keys(request, scope, window, extra=(), client=True):
    bucket = int(time.time() // window)
    keys = []
    if client:
        keys.append(f'rl:{scope}:ip:{client_ip(request)}:{bucket}')
        session_key = getattr(request, 'session', None) and request.session.session_key
        if session_key:
            keys.append(f'rl:{scope}:s:{session_key}:{bucket}')
    for kind, value in extra:
        keys.append(f'rl:{scope}:{kind}:{_digest(value)}:{bucket}')
    return keys


def is_limited(request, scope, extra=(), client=True):
    """True if this client already used up its attempts for scope (does not count one)."""
    allowed, window = _limit(scope)
    return any((cache.get(key) or 0) >= allowed
               for key in _keys(request, scope, window, extra, client))


def hit(request, scope, extra=(), client=True):
    """Count one attempt. Returns False when the client is over the limit."""
    allowed, window = _limit(scope)
    over = False
    for key in _keys(request, scope, window, extra, client):
        cache.add(key, 0, timeout=window + 1)
        try:
            count = cache.incr(key)
        except ValueError:  # expired between add and incr
            cache.set(key, 1, timeout=window + 1)
            count = 1
        over = over or count > allowed
    return not over


def limit_failed_logins(login_view):
    """Wrap a login view that answers a failed POST with 200 and a success with a redirect
    (the stock Django admin login): failures count against scope 'login', per IP and username."""
    @functools.wraps(login_view)
    def wrapper(request, *args, **kwargs):
        if request.method != 'POST':
            return login_view(request, *args, **kwargs)
        identities = [('ip', client_ip(request)),
                      ('admin-u', (request.POST.get('username') or '').strip().lower())]
        if is_limited(request, 'login', identities, client=False):
            return HttpResponse('Too many sign-in attempts. Please wait 15 minutes and try again.',
                                status=429, content_type='text/plain')
        response = login_view(request, *args, **kwargs)
        if response.status_code != 302:
            hit(request, 'login', identities, client=False)
        return response
    wrapper.aria_rate_limited = True
    return wrapper


class Lock:
    """A best-effort lock on the shared cache: at most one holder per name until released or
    `ttl` seconds pass (the TTL frees a lock whose holder died). Used to allow one open chatbot
    stream per account and one AI-wording call per session."""

    def __init__(self, name, ttl):
        self.key = f'lock:{_digest(name)}'
        self.ttl = ttl
        self.token = None

    def acquire(self):
        token = secrets.token_hex(8)
        if cache.add(self.key, token, timeout=self.ttl):
            self.token = token
            return True
        return False

    def release(self):
        if self.token is not None and cache.get(self.key) == self.token:
            cache.delete(self.key)
        self.token = None
