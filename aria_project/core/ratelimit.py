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

IPv6 (security review L4): one host usually owns a whole /64 and can rotate through it, so every
counter keys an IPv6 client by its /64 network (ip_bucket); IPv4 clients stay per address.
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
    # failed sign-ins (only failures count), three buckets (see "Sign-in limits" below):
    # strict per (client IP, lowercased username) pair, per IP across usernames, and a loose
    # per-username cap across all IPs
    'login': (10, 15 * 60),
    'login_ip': (30, 15 * 60),
    'login_user': (100, 15 * 60),
    # registration attempts per IP
    'register': (10, 60 * 60),
    # customer refund confirmations (incl. refused duplicates), per account
    'refund_request': (20, 60 * 60),
    # policy chatbot questions, per account and per IP
    'chat': (20, 10 * 60),
    # policy chatbot questions per account per (UTC) day; the cap is settings.ARIA_CHAT_DAILY_LIMIT
    'chat_daily': lambda: (settings.ARIA_CHAT_DAILY_LIMIT, 24 * 60 * 60),
    # AI consent given/withdrawn (each POST writes the session), per session and IP
    'chat_consent': (20, 10 * 60),
    # Ask Aria questions from guests per (UTC) day, per session and per IP (Final review B-M6);
    # the cap is settings.ARIA_ASSISTANT_GUEST_DAILY_LIMIT
    'assistant_guest_daily': lambda: (settings.ARIA_ASSISTANT_GUEST_DAILY_LIMIT, 24 * 60 * 60),
    # verification emails (profile email change + resend), per account and per IP
    'email_verify': (5, 60 * 60),
    # CSP violation reports (browsers send them unauthenticated), per IP
    'csp_report': (30, 10 * 60),
}


def _limit(scope):
    limit = getattr(settings, 'ARIA_RATE_LIMITS', {}).get(scope, DEFAULT_LIMITS[scope])
    return limit() if callable(limit) else limit


def _valid_ip(value):
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def ip_bucket(ip):
    """The rate-limit identity of a client IP: an IPv4 address as is, an IPv6 address as its /64
    network (an IPv4-mapped IPv6 address is the IPv4 address). Anything unparsable is kept as is."""
    try:
        address = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return ip
    if address.version == 6:
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network(f'{address}/64', strict=False))
    return str(address)


def _from_trusted_proxy(remote_addr):
    cidrs = getattr(settings, 'ARIA_TRUSTED_PROXY_CIDRS', [])
    if not cidrs:
        return True  # the platform guarantees every request arrives through its proxy
    address = _valid_ip(remote_addr)
    if address is None:
        return False
    address = ipaddress.ip_address(address)
    # settings parse the env value into networks at startup; ip_network() also takes a string
    # (tests override the setting with strings)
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
        keys.append(f'rl:{scope}:ip:{ip_bucket(client_ip(request))}:{bucket}')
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


# --- Sign-in limits -------------------------------------------------------------------------
# Counting per username alone lets anyone lock a staff account out with 10 wrong passwords, so the
# strict limit is keyed on the (IP, username) pair: the attacker's IP is locked, the real user on
# another IP is not. A per-IP cap stops one address spraying many usernames; a loose per-username
# cap (all IPs) still stops distributed guessing. Each key embeds "generation" counters so that
# `clear_login_limits` can unlock a username / IP / everything without enumerating cache keys.
LOGIN_GEN_ALL = 'rl:login:gen:all'


def _gen_key(kind, value):
    return f'rl:login:gen:{kind}:{_digest(value)}'


def _login_parts(request, username, namespace=''):
    ip = ip_bucket(client_ip(request))  # canonical form (IPv6: its /64), as clear_login_limits uses
    user = f'{namespace}{(username or "").strip().lower()}'
    gens = cache.get_many([LOGIN_GEN_ALL, _gen_key('ip', ip), _gen_key('u', user)])
    g_all = gens.get(LOGIN_GEN_ALL, 0)
    g_ip = gens.get(_gen_key('ip', ip), 0)
    g_user = gens.get(_gen_key('u', user), 0)
    return {
        'login': [('pair', f'{ip}|{user}|{g_all}|{g_ip}|{g_user}')],
        'login_ip': [('ip', f'{ip}|{g_all}|{g_ip}')],
        'login_user': [('u', f'{user}|{g_all}|{g_user}')],
    }


def login_limited(request, username, namespace=''):
    """True if this (IP, username) pair, this IP or this username is over its failure limit."""
    return any(is_limited(request, scope, extra, client=False)
               for scope, extra in _login_parts(request, username, namespace).items())


def login_failed(request, username, namespace=''):
    """Count one failed sign-in against all three buckets."""
    for scope, extra in _login_parts(request, username, namespace).items():
        hit(request, scope, extra, client=False)


def clear_login_limits(username=None, ip=None):
    """Unlock sign-ins: one username (all IPs), one IP (all usernames), or both given (their pair
    plus each on its own); with neither, everyone. Returns a short description of what was reset."""
    stamp = time.time_ns()
    if username is None and ip is None:
        cache.set(LOGIN_GEN_ALL, stamp, timeout=None)
        return 'all sign-in limits'
    if username is not None:
        user = username.strip().lower()
        for namespace in ('', 'admin:'):
            cache.set(_gen_key('u', namespace + user), stamp, timeout=None)
    if ip is not None:
        cache.set(_gen_key('ip', ip_bucket(ip.strip())), stamp, timeout=None)
    return 'sign-in limits for ' + ' and '.join(
        part for part in (username and f'username {username.strip().lower()}', ip and f'IP {ip.strip()}') if part)


def limit_failed_logins(login_view):
    """Wrap a login view that answers a failed POST with 200 and a success with a redirect
    (the stock Django admin login): failures count against the sign-in limits above."""
    @functools.wraps(login_view)
    def wrapper(request, *args, **kwargs):
        if request.method != 'POST':
            return login_view(request, *args, **kwargs)
        username = request.POST.get('username') or ''
        if login_limited(request, username, 'admin:'):
            return HttpResponse('Too many sign-in attempts from here or for this account. Wait 15 minutes or ask an admin to unlock.',
                                status=429, content_type='text/plain')
        response = login_view(request, *args, **kwargs)
        if response.status_code != 302:
            login_failed(request, username, 'admin:')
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
