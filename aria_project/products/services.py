"""Admin pricing writes (analytics "Pricing & promotions"): Set price, Create sale and End sale.

Every list-price change writes a PriceChange audit row in the same transaction as the
price update. Callers pass the price they saw (`expected_price`): if someone else changed
it in the meantime (or the same form was submitted twice) the change is refused, not
silently applied on top.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from accounts.models import ROLE_ADMIN

from .models import Category, PriceChange, Product, Promotion

MAX_PRICE = Decimal('99999999.99')   # max_digits=10, decimal_places=2
MIN_PERCENT, MAX_PERCENT = 1, 90


class PricingError(Exception):
    pass


class StalePrice(PricingError):
    def __init__(self, current):
        super().__init__('The price was changed by someone else.')
        self.current = current


def _require_admin(actor):
    if actor is None or actor.account_type != ROLE_ADMIN:
        raise PricingError('Only an admin can change prices.')


def parse_price(raw):
    """Decimal with 2 places, >= 0 and within the column size; raises PricingError."""
    try:
        value = Decimal(str(raw).strip().replace(',', ''))
    except (InvalidOperation, ValueError):
        raise PricingError('Enter a price like 249.00.')
    if not value.is_finite():
        raise PricingError('Enter a price like 249.00.')
    if value < 0:
        raise PricingError('The price can’t be negative.')
    if value > MAX_PRICE:
        raise PricingError('That price is too large.')
    if value != value.quantize(Decimal('0.01')):
        raise PricingError('Use at most 2 decimal places.')
    return value.quantize(Decimal('0.01'))


def record_price_change(product, old_price, actor, source):
    """Audit row for a price already changed on `product` (caller holds the row lock)."""
    return PriceChange.objects.create(product=product, old_price=old_price,
                                      new_price=product.unit_price, changed_by=actor, source=source)


def set_price(actor, product_id, new_price, expected_price):
    _require_admin(actor)
    new_price = parse_price(new_price)
    expected_price = parse_price(expected_price)
    with transaction.atomic():
        product = Product.objects.select_for_update().get(pk=product_id)
        if product.unit_price != expected_price:
            raise StalePrice(product.unit_price)
        if product.unit_price == new_price:
            raise PricingError('That is already the price.')
        old = product.unit_price
        product.unit_price = new_price
        product.save(update_fields=['unit_price', 'updated_at'])
        return record_price_change(product, old, actor, PriceChange.Source.SET_PRICE)


@dataclass
class SaleInput:
    name: str
    percent_off: int
    starts_at: object
    ends_at: object
    product_ids: list
    category_id: int | None


def create_sale(actor, data):
    """Validated server-side again here (the form is only the first layer)."""
    _require_admin(actor)
    name = (data.name or '').strip()
    if not name:
        raise PricingError('Give the sale a name.')
    if not (MIN_PERCENT <= int(data.percent_off) <= MAX_PERCENT):
        raise PricingError(f'The discount must be {MIN_PERCENT}–{MAX_PERCENT}% off.')
    if data.ends_at <= data.starts_at:
        raise PricingError('The sale must end after it starts.')
    if not data.product_ids and data.category_id is None:
        raise PricingError('Choose a category or at least one product.')
    with transaction.atomic():
        category = None
        if data.category_id is not None:
            category = Category.objects.filter(pk=data.category_id).first()
            if category is None:
                raise PricingError('That category no longer exists.')
        products = list(Product.objects.filter(pk__in=data.product_ids, is_active=True))
        if len(products) != len(set(data.product_ids)):
            raise PricingError('One of the chosen products is no longer for sale.')
        promotion = Promotion.objects.create(
            name=name[:120], percent_off=int(data.percent_off), starts_at=data.starts_at,
            ends_at=data.ends_at, category=category, created_by=actor,
        )
        if products:
            promotion.products.set(products)
        return promotion


class SaleAlreadyOver(PricingError):
    pass


def end_sale(actor, promotion_id):
    """Stops a promotion now, under its row lock. A live sale gets ends_at = now (it ran until now,
    so its results still count, as "Ended"); a scheduled one never started, so it is switched off
    (is_active = False) and keeps its dates. Returns (promotion, 'ended' | 'switched_off').
    Raises Promotion.DoesNotExist, or SaleAlreadyOver when it has already ended or is off."""
    _require_admin(actor)
    with transaction.atomic():
        promotion = Promotion.objects.select_for_update().get(pk=promotion_id)
        now = timezone.now()
        if not promotion.is_active:
            raise SaleAlreadyOver(f'“{promotion.name}” is already switched off.')
        if promotion.ends_at <= now:
            raise SaleAlreadyOver(f'“{promotion.name}” has already ended.')
        if promotion.starts_at > now:
            promotion.is_active = False
            promotion.save(update_fields=['is_active', 'updated_at'])
            return promotion, 'switched_off'
        promotion.ends_at = now
        promotion.save(update_fields=['ends_at', 'updated_at'])
        return promotion, 'ended'
