"""Release/rollback safety (docs/deploy.md): a NOT NULL column added in this release has a
database-side default, so the previous revision, which doesn't know the column, can still insert
rows between `migrate` and the traffic switch, and after a rollback (C-M6)."""
from django.apps import apps
from django.db import connection
from django.test import TestCase

# (app label, model, field) for every NOT NULL column added on feature/aria-v2
NEW_NOT_NULL = [
    ('accounts', 'Profile', 'pending_email'),
    ('products', 'Category', 'nav_label'),
    ('products', 'Category', 'position'),
    ('refunds', 'Refund', 'payout_attempt'),
    ('refunds', 'Refund', 'refunded_outside'),
]


class RollbackDefaultTests(TestCase):
    def test_new_not_null_columns_have_a_database_default(self):
        missing = []
        with connection.cursor() as cursor:
            for app, model, name in NEW_NOT_NULL:
                field = apps.get_model(app, model)._meta.get_field(name)
                cursor.execute(
                    'SELECT is_nullable, column_default FROM information_schema.columns '
                    'WHERE table_name = %s AND column_name = %s',
                    [field.model._meta.db_table, field.column])
                nullable, default = cursor.fetchone()
                if nullable == 'NO' and default is None:
                    missing.append(f'{field.model._meta.db_table}.{field.column}')
        self.assertEqual(missing, [])

    def test_old_revision_can_still_insert_a_category(self):
        # the previous revision's INSERT lists only the columns it knew
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO categories (name, description) VALUES ('Old revision', '') "
                           'RETURNING nav_label, position')
            self.assertEqual(cursor.fetchone(), ('', 100))
