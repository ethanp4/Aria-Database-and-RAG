"""Refund queue sort indexes (Task 12 performance): EXPLAIN on the seed showed a sort by risk
joined every refund to its order (a parallel seq scan of orders) before taking the first 26
rows. CONCURRENTLY: non-atomic, direct (non-pooled) connection (docs/deploy.md)."""
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models
from django.db.models import F, Q


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('refunds', '0003_refund_idx_refunds_decided_and_more'),
    ]

    operations = [
        AddIndexConcurrently(
            model_name='refund',
            index=models.Index(F('risk_score').desc(), 'created_at', 'refund_id', name='idx_refunds_risk_sort'),
        ),
        AddIndexConcurrently(
            model_name='refund',
            index=models.Index(F('amount').desc(), F('refund_id').desc(), name='idx_refunds_amount_sort'),
        ),
        AddIndexConcurrently(
            model_name='refund',
            index=models.Index(F('risk_score').desc(), 'created_at', 'refund_id', name='idx_refunds_open_risk',
                               condition=Q(status='requested')),
        ),
    ]
