"""Newest-first index on inventory_movements (admin dashboard sorts by created_at, pk).
CONCURRENTLY: non-atomic, direct connection (docs/deploy.md)."""
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('orders', '0006_search_trgm_indexes'),
        ('products', '0005_price_change'),
    ]

    operations = [
        AddIndexConcurrently(
            model_name='inventorymovement',
            index=models.Index(fields=['created_at', 'movement_id'], name='idx_inv_movements_created'),
        ),
    ]
