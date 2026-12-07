"""Trigram indexes for staff order/refund search by contact email or name, and drop the unused
single-column idx_order_items_product (Task 12 performance).

EXPLAIN on the 120k-order seed: the staff search read every order (seq/backward index scan
with a filter, 400 ms-2.4 s); pg_stat_user_indexes showed 0 scans on idx_order_items_product,
whose lookups idx_order_items_product_order (product, -order) also serves. CONCURRENTLY needs a
non-atomic migration and a direct, non-pooled connection (docs/deploy.md).
"""
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.contrib.postgres.operations import (
    AddIndexConcurrently, RemoveIndexConcurrently, TrigramExtension,
)
from django.db import migrations
from django.db.models.functions import Upper


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('accounts', '0007_profile_search_trgm_indexes'),
        ('orders', '0005_analytics_indexes'),
        ('payments', '0002_payment_refunded_amount_and_more'),
    ]

    operations = [
        TrigramExtension(),
        RemoveIndexConcurrently(
            model_name='orderitem',
            name='idx_order_items_product',
        ),
        AddIndexConcurrently(
            model_name='order',
            index=GinIndex(OpClass(Upper('contact_email'), name='gin_trgm_ops'), name='idx_orders_email_trgm'),
        ),
        AddIndexConcurrently(
            model_name='order',
            index=GinIndex(OpClass(Upper('contact_name'), name='gin_trgm_ops'), name='idx_orders_name_trgm'),
        ),
    ]
