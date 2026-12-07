from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

NONNEG_MONEY = [MinValueValidator(Decimal('0.00'))]

class Category(models.Model):
    category_id = models.BigAutoField(primary_key=True)
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True, null=True)
    # storefront header/footer/landing: a short label ("Dive computers") and the display order
    nav_label = models.CharField('Short label', max_length=30, blank=True, default='', db_default='',
                                 help_text='Shown in the store menu, e.g. "Dive computers". Leave blank to use the name.')
    position = models.PositiveSmallIntegerField('Display order', default=100, db_default=100,
                                                help_text='Lower numbers come first in the store menu.')

    class Meta:
        db_table = 'categories'

    def __str__(self):
        return self.name

    @property
    def short_name(self):
        return self.nav_label or self.name

class Product(models.Model):
    product_id = models.BigAutoField(primary_key=True)
    sku = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    category = models.ForeignKey('Category', on_delete=models.SET_NULL, null=True, blank=True)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2, validators=NONNEG_MONEY)
    # unit cost to Aria, for margin reporting; staff/admin only
    cost = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'),
                               validators=NONNEG_MONEY)
    currency = models.CharField(max_length=3, default='CAD')
    stock_quantity = models.IntegerField(default=0, validators=[MinValueValidator(0)])
    # static path, e.g. 'img/photos/fins.png' (rendered with {% static %})
    image = models.CharField(max_length=255, blank=True, default='')
    # rows for the size guide / Ask Aria, e.g. [{"size": "M", "eu": "40-41", "us": "7-8"}]
    size_chart = models.JSONField(null=True, blank=True)
    # catalogue facts, e.g. {"thickness_mm": 5, "fitting": "open heel", "colour": "black"}
    attributes = models.JSONField(default=dict, blank=True)
    reorder_level = models.IntegerField(default=10)
    is_active = models.BooleanField(default=True)
    #when inserting with raw sql u need to use now() for the next 2 columns
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'products'
        indexes = [
            models.Index(fields=['sku'], name='idx_products_sku'),
            models.Index(fields=['category'], name='idx_products_category'),
            models.Index(fields=['name'], name='idx_products_name'),
            models.Index(fields=['is_active'], name='idx_products_active', condition=models.Q(is_active=True)),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(stock_quantity__gte=0),
                name='product_stock_nonnegative',
            ),
            models.CheckConstraint(condition=models.Q(unit_price__gte=0), name='product_price_nonneg'),
            models.CheckConstraint(condition=models.Q(cost__gte=0), name='product_cost_nonneg'),
        ]

    def __str__(self):
        return self.name


class InventoryMovement(models.Model):
    class Reason(models.TextChoices):
        SALE = 'SALE', 'Sale'
        RESTOCK = 'RESTOCK', 'Restock'
        REFUND = 'REFUND', 'Refund'
        ADJUSTMENT = 'ADJUSTMENT', 'Adjustment'

    movement_id = models.BigAutoField(primary_key=True)
    product = models.ForeignKey(
        Product,
        on_delete=models.RESTRICT,
        related_name='inventory_movements',
    )
    change_qty = models.IntegerField()
    reason = models.CharField(max_length=20, choices=Reason.choices)
    reference_order = models.ForeignKey(
        'orders.Order',
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name='inventory_movements',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'inventory_movements'
        indexes = [
            # newest movements first (admin dashboard); one movement per sold line, so this table
            # grows faster than orders
            models.Index(fields=['created_at', 'movement_id'], name='idx_inv_movements_created'),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(reason__in=['SALE', 'RESTOCK', 'REFUND', 'ADJUSTMENT']),
                name='inv_mov_reason_valid',
            ),
        ]

    def __str__(self):
        return f'{self.product}: {self.change_qty:+} ({self.get_reason_display()})'


# admin "Pricing & promotions": a percentage off for a time window, applied to the listed
# products and/or every product in one category. When several promotions match a product,
# the largest discount wins (they never stack). See orders.pricing.current_price.
class Promotion(models.Model):
    promotion_id = models.BigAutoField(primary_key=True)
    name = models.CharField(max_length=120)
    percent_off = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(90)],
    )
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    products = models.ManyToManyField(Product, blank=True, related_name='promotions')
    category = models.ForeignKey(
        Category, on_delete=models.PROTECT, null=True, blank=True, related_name='promotions',
    )
    created_by = models.ForeignKey(
        'accounts.Account', on_delete=models.PROTECT, related_name='promotions_created',
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'promotions'
        indexes = [
            models.Index(fields=['is_active', 'starts_at', 'ends_at'], name='idx_promotions_window'),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(percent_off__gte=1) & models.Q(percent_off__lte=90),
                name='promotion_percent_off_range',
            ),
            models.CheckConstraint(
                condition=models.Q(ends_at__gt=models.F('starts_at')),
                name='promotion_ends_after_start',
            ),
        ]

    def __str__(self):
        return f'{self.name} ({self.percent_off}% off)'


class AppendOnlyError(Exception):
    pass


# audit trail for list-price changes (admin "Set price" and the product edit form):
# who changed it, from what, to what, and when. Append-only.
class PriceChange(models.Model):
    class Source(models.TextChoices):
        SET_PRICE = 'set_price', 'Set price'
        PRODUCT_EDIT = 'product_edit', 'Product edit'

    price_change_id = models.BigAutoField(primary_key=True)
    product = models.ForeignKey(Product, on_delete=models.RESTRICT, related_name='price_changes')
    old_price = models.DecimalField(max_digits=10, decimal_places=2)
    new_price = models.DecimalField(max_digits=10, decimal_places=2)
    changed_by = models.ForeignKey('accounts.Account', on_delete=models.RESTRICT, related_name='+')
    source = models.CharField(max_length=20, choices=Source.choices)
    changed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'price_changes'
        indexes = [
            models.Index(fields=['product', '-changed_at'], name='idx_price_changes_product'),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(old_price__gte=0) & models.Q(new_price__gte=0),
                name='price_change_nonneg',
            ),
            models.CheckConstraint(
                condition=models.Q(source__in=['set_price', 'product_edit']),
                name='price_change_source_valid',
            ),
        ]

    def __str__(self):
        return f'{self.product_id}: {self.old_price} -> {self.new_price}'

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AppendOnlyError('Price changes cannot be edited.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyError('Price changes cannot be deleted.')
