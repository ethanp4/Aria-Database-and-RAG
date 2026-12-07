"""Small helpers shared by the seed_business generator modules."""
import contextlib
import re
from decimal import ROUND_HALF_UP, Decimal

from accounts.models import Account, Address, Profile
from core.models import SupportMessage
from orders.models import Order
from payments.models import Payment
from products.models import InventoryMovement, PriceChange, Product, Promotion
from refunds.models import DuplicateRefundFlag, Refund, RefundEvent

CENT = Decimal('0.01')
BATCH = 2_000


def _money(value):
    return value.quantize(CENT, ROUND_HALF_UP)


def _pick(rng, dist):
    return rng.choices([v for v, _ in dist], weights=[w for _, w in dist])[0]


def _slug(text):
    return re.sub(r'[^a-z0-9]', '', text.lower())


def scaled(n, scale, minimum):
    return max(minimum, int(round(n * scale)))


# auto_now / auto_now_add would overwrite historical timestamps on bulk_create
@contextlib.contextmanager
def historical_timestamps():
    models = (Account, Profile, Address, Product, InventoryMovement, Promotion, PriceChange, Order,
              Payment, Refund, RefundEvent, DuplicateRefundFlag, SupportMessage)
    saved = []
    for model in models:
        for f in model._meta.concrete_fields:
            if getattr(f, 'auto_now', False) or getattr(f, 'auto_now_add', False):
                saved.append((f, f.auto_now, f.auto_now_add))
                f.auto_now = f.auto_now_add = False
    try:
        yield
    finally:
        for f, auto_now, auto_now_add in saved:
            f.auto_now, f.auto_now_add = auto_now, auto_now_add


def _next_id(model):
    pk = model._meta.pk.attname
    return (model.objects.order_by(f'-{pk}').values_list(pk, flat=True).first() or 0) + 1
