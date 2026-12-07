"""TEMPORARY. No real money moves. Replace with a Stripe gateway; see docs/follow-ups.md."""
import threading
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string


@dataclass(frozen=True)
class GatewayResult:
    ok: bool
    ref: str
    error: str | None = None


class GatewayTimeout(Exception):
    pass


class PaymentGateway(Protocol):
    def authorize(self, token: str, amount) -> GatewayResult: ...
    def capture(self, ref: str) -> GatewayResult: ...
    def void(self, ref: str) -> GatewayResult: ...

    # refund part or all of a captured payment. must be idempotent on idempotency_key:
    # a repeated key returns the first result and never moves money twice.
    def refund(self, payment, amount, idempotency_key: str) -> GatewayResult: ...


# outcomes depend only on the token, which is embedded in the ref.
# refunds are remembered per idempotency key across instances (get_gateway() builds a new
# instance per call), like a real provider's server-side idempotency.
class FakeGateway:
    _refunds: dict[str, tuple[str, object, GatewayResult]] = {}
    _refunded: dict[str, object] = {}
    _refund_lock = threading.Lock()

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def _record(self, action, value):
        with self._lock:
            self.calls.append((action, value))

    @staticmethod
    def _token_from_ref(ref):
        return ref.removeprefix('fake_').rsplit('_', 1)[0]

    def authorize(self, token, amount):
        self._record('authorize', token)
        if token == 'tok_timeout_authorize':
            raise GatewayTimeout('authorize timed out')
        if token == 'tok_decline':
            return GatewayResult(ok=False, ref='', error='card_declined')
        if token in ('tok_ok', 'tok_timeout_capture'):
            return GatewayResult(ok=True, ref=f'fake_{token}_{uuid.uuid4().hex}', error=None)
        return GatewayResult(ok=False, ref='', error='invalid_token')

    def capture(self, ref):
        self._record('capture', ref)
        if self._token_from_ref(ref) == 'tok_timeout_capture':
            raise GatewayTimeout('capture timed out')
        return GatewayResult(ok=True, ref=ref, error=None)

    def void(self, ref):
        self._record('void', ref)
        return GatewayResult(ok=True, ref=ref, error=None)

    # same key -> same result, no second refund. the key may not be reused for another
    # payment or amount, and refunds on one capture never exceed the captured amount.
    def refund(self, payment, amount, idempotency_key):
        self._record('refund', idempotency_key)
        amount = Decimal(amount)
        charge = payment.gateway_ref or ''
        with FakeGateway._refund_lock:
            seen = FakeGateway._refunds.get(idempotency_key)
            if seen is not None:
                seen_charge, seen_amount, result = seen
                if (seen_charge, seen_amount) != (charge, amount):
                    return GatewayResult(ok=False, ref='', error='idempotency_key_reused')
                return result
            already = FakeGateway._refunded.get(charge, Decimal('0.00'))
            if not charge or amount <= 0 or already + amount > Decimal(payment.amount):
                result = GatewayResult(ok=False, ref='', error='invalid_refund_amount')
            else:
                FakeGateway._refunded[charge] = already + amount
                result = GatewayResult(ok=True, ref=f're_{uuid.uuid4().hex}', error=None)
            FakeGateway._refunds[idempotency_key] = (charge, amount, result)
            return result


def get_gateway() -> PaymentGateway:
    return import_string(settings.ARIA_PAYMENT_GATEWAY)()


def check_gateway_allowed():
    """Refuse to start with FakeGateway unless ARIA_ALLOW_FAKE_GATEWAY is explicitly true.

    Called from PaymentsConfig.ready(), so manage.py commands, runserver and gunicorn all stop
    before serving. A dedicated setting, not DEBUG: the test runner forces DEBUG=False and
    production must never accept fake cards just because someone left DEBUG unset.
    """
    try:
        gateway_class = import_string(settings.ARIA_PAYMENT_GATEWAY)
    except ImportError as exc:
        raise ImproperlyConfigured(f'ARIA_PAYMENT_GATEWAY {settings.ARIA_PAYMENT_GATEWAY!r} cannot be imported') from exc
    is_fake = isinstance(gateway_class, type) and issubclass(gateway_class, FakeGateway)
    if is_fake and not getattr(settings, 'ARIA_ALLOW_FAKE_GATEWAY', False):
        raise ImproperlyConfigured(
            'ARIA_PAYMENT_GATEWAY is the FakeGateway (test cards, no real money). Set '
            'ARIA_ALLOW_FAKE_GATEWAY=true only for local development, tests and demo deployments, '
            'or configure a real gateway (docs/follow-ups.md).'
        )
