"""Daily rollups read by the analytics tabs (analytics/rollups.py builds them). Derived data:
rebuild them any time with `manage.py refresh_analytics_rollups --rebuild`."""
from django.db import models

from products.models import Product


class DailyOrderRollup(models.Model):
    """Orders created per day x ship country x region."""
    day = models.DateField()
    ship_country = models.CharField(max_length=2)
    ship_region = models.CharField(max_length=100)
    paid = models.IntegerField(default=0)
    # items + shipping charged, excl. tax (paid orders)
    revenue = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    # total charged incl. tax (paid orders)
    collected = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    declined = models.IntegerField(default=0)
    oos = models.IntegerField(default=0)

    class Meta:
        db_table = 'analytics_daily_orders'
        constraints = [
            models.UniqueConstraint(fields=['day', 'ship_country', 'ship_region'], name='analytics_daily_orders_key'),
        ]


class DailyProductRollup(models.Model):
    """Units and revenue (line totals) of paid orders per day x ship country x product."""
    day = models.DateField()
    ship_country = models.CharField(max_length=2)
    product = models.ForeignKey(Product, on_delete=models.RESTRICT, related_name='+')
    units = models.IntegerField(default=0)
    revenue = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    class Meta:
        db_table = 'analytics_daily_products'
        constraints = [
            models.UniqueConstraint(fields=['day', 'ship_country', 'product'], name='analytics_daily_products_key'),
        ]


class RollupState(models.Model):
    """The contiguous range of complete days [first_day, last_day] the rollup rows cover."""
    key = models.CharField(max_length=40, primary_key=True)
    first_day = models.DateField(null=True)
    last_day = models.DateField(null=True)
    refreshed_at = models.DateTimeField(null=True)

    class Meta:
        db_table = 'analytics_rollup_state'
