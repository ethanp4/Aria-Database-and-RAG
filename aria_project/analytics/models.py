"""Daily rollups read by the analytics tabs (analytics/rollups.py builds them). Derived data:
rebuild them any time with `manage.py refresh_analytics_rollups --rebuild`."""
from django.db import models

from accounts.models import Account
from orders.models import Carrier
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


class DailyShippingRollup(models.Model):
    """Hourly histograms per day x ship country x carrier: `shipped` = orders shipped that day
    whose payment-to-shipping time was `hours` whole hours (floored); `delivered` = orders
    delivered that day whose shipping-to-delivery time was `hours` whole hours. Medians,
    on-time shares and time buckets of the Operations tab are read from these counts."""
    day = models.DateField()
    ship_country = models.CharField(max_length=2)
    carrier = models.ForeignKey(Carrier, on_delete=models.SET_NULL, null=True, related_name='+', db_index=False)
    hours = models.IntegerField()
    shipped = models.IntegerField(default=0)
    delivered = models.IntegerField(default=0)

    class Meta:
        db_table = 'analytics_daily_shipping'
        # no unique key: a deleted carrier turns its rows into "no carrier" rows (as on the orders)
        indexes = [models.Index(fields=['day'], name='analytics_daily_shipping_day'),
                   # deleting a carrier sets its rows to NULL: find them without a scan
                   models.Index(fields=['carrier'], name='analytics_daily_shipping_carr')]


class DailyCustomerRollup(models.Model):
    """Paid orders per day x ship country x signed-in customer, with the account's sign-up time,
    so distinct, repeat and new customers of any range are exact without reading the orders.
    Narrow rows: a 12-month count reads about a tenth of the bytes of the orders table."""
    day = models.DateField()
    ship_country = models.CharField(max_length=2)
    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name='+', db_index=False)
    orders = models.IntegerField(default=0)
    joined = models.DateTimeField()

    class Meta:
        db_table = 'analytics_daily_customers'
        constraints = [
            models.UniqueConstraint(fields=['day', 'ship_country', 'account'], name='analytics_daily_customers_key'),
        ]
        # deleting an account cascades to its rows: find them without a scan
        indexes = [models.Index(fields=['account'], name='analytics_daily_customers_acct')]


class DailyStatusRollup(models.Model):
    """Orders created per day x ship country x status, as of the last refresh. Statuses keep moving
    after the day is over (confirmed -> shipped -> refunded), so the refresh re-counts the last
    STATUS_RECHECK_DAYS days every run and the tabs read the last STATUS_LIVE_DAYS days live
    (analytics/rollups.py)."""
    day = models.DateField()
    ship_country = models.CharField(max_length=2)
    status = models.CharField(max_length=20)
    orders = models.IntegerField(default=0)

    class Meta:
        db_table = 'analytics_daily_status'
        constraints = [
            models.UniqueConstraint(fields=['day', 'ship_country', 'status'], name='analytics_daily_status_key'),
        ]


class RollupState(models.Model):
    """The contiguous range of complete days [first_day, last_day] the rollup rows cover."""
    key = models.CharField(max_length=40, primary_key=True)
    first_day = models.DateField(null=True)
    last_day = models.DateField(null=True)
    refreshed_at = models.DateTimeField(null=True)

    class Meta:
        db_table = 'analytics_rollup_state'
