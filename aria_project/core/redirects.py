"""Safe "return to" URLs from user input (?next=, a hidden form field).

Only a same-site path is accepted: it must start with "/" and pass Django's
url_has_allowed_host_and_scheme, so "javascript:", "data:", "//evil.example" and
"https://evil.example" all fall back to the default.
"""
from django.utils.http import url_has_allowed_host_and_scheme


def safe_next_url(request, target, default):
    """`target` if it is a same-site path, else `default` (an already reversed URL)."""
    target = target or ''
    if target.startswith('/') and url_has_allowed_host_and_scheme(
            target, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return target
    return default
