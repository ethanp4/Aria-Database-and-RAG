"""Trigram indexes for staff search by customer name/email (Task 12 performance).

pg_trgm ships with Postgres (and Neon); CREATE EXTENSION IF NOT EXISTS is a no-op when it is
already there. Reversing leaves the extension in place (other apps' trigram indexes, e.g.
orders/0006, use it; DROP EXTENSION would fail or cascade). The indexes are built CONCURRENTLY (no write lock on a live table), which needs
a non-atomic migration and a direct, non-pooled connection (docs/deploy.md).
"""
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations
from django.db.models.functions import Upper


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('accounts', '0006_profile_department_job_title'),
    ]

    operations = [
        migrations.RunSQL('CREATE EXTENSION IF NOT EXISTS pg_trgm', reverse_sql=migrations.RunSQL.noop),
        AddIndexConcurrently(
            model_name='profile',
            index=GinIndex(OpClass(Upper('first_name'), name='gin_trgm_ops'), name='idx_profiles_first_trgm'),
        ),
        AddIndexConcurrently(
            model_name='profile',
            index=GinIndex(OpClass(Upper('last_name'), name='gin_trgm_ops'), name='idx_profiles_last_trgm'),
        ),
        AddIndexConcurrently(
            model_name='profile',
            index=GinIndex(OpClass(Upper('email'), name='gin_trgm_ops'), name='idx_profiles_email_trgm'),
        ),
    ]
