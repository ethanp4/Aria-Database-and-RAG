"""seed_business: business-scenario seed data (Task 9), run at a tiny scale."""
import uuid
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.contrib.auth.hashers import check_password
from django.contrib.sessions.models import Session
from django.core.management import CommandError, call_command
from django.db import connection
from django.db.models import Count, Q, Sum
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from accounts.models import ROLE_ADMIN, ROLE_CUSTOMER, ROLE_STAFF, Account, Profile
from core.models import SupportMessage
from core.seed.verify import verify
from orders.models import Order
from payments.models import Payment
from products.models import InventoryMovement, Product, Promotion
from refunds.models import DuplicateRefundFlag, Refund, RefundEvent

SCALE = '0.002'
STAFF_PW = 'Staff-Only-Key-2026'
NOW = '2026-12-06T15:00:00+00:00'


def seed(*extra, **kwargs):
    out = StringIO()
    call_command('seed_business', '--scale', SCALE, '--seed', '7', '--password', 'dev-only-pw',
                 '--staff-password', STAFF_PW, '--now', NOW, *extra, stdout=out, **kwargs)
    return out.getvalue()


# TransactionTestCase: the command commits its own transaction and is run more than once
class SeedBusinessTests(TransactionTestCase):

    def test_tiny_scale_passes_verify_and_counts_scale(self):
        output = seed()
        self.assertIn('verify: all checks passed', output)
        self.assertEqual(verify(), [])

        # 0.002 x 120,000 orders, 60,000 customers, 350 staff (min 4) and 10 admins (min 1)
        self.assertEqual(Order.objects.count(), 240)
        self.assertEqual(Account.objects.filter(account_type=ROLE_CUSTOMER).count(), 120)
        self.assertGreaterEqual(Account.objects.filter(account_type=ROLE_STAFF).count(), 4)
        self.assertGreaterEqual(Account.objects.filter(account_type=ROLE_ADMIN).count(), 1)
        self.assertGreaterEqual(Product.objects.count(), 140)
        self.assertEqual(Promotion.objects.filter(is_active=True).count(), 5)

        statuses = dict(Order.objects.values_list('status').annotate(n=Count('pk')))
        self.assertGreater(statuses.get('DELIVERED', 0), 150)
        self.assertGreater(statuses.get('CONFIRMED', 0), 0, 'staff order list needs open orders')
        self.assertGreater(statuses.get('PAYMENT_FAILED', 0), 0)
        self.assertGreater(Refund.objects.count(), 0)
        self.assertGreater(Refund.objects.filter(status__in=['requested', 'approved']).count(), 0)
        self.assertGreater(SupportMessage.objects.count(), 0)

    def test_sensitive_data_rules(self):
        seed()
        # token + last4 only, synthetic people only
        self.assertFalse(Payment.objects.filter(token__regex=r'^[0-9]{12,19}$').exists())
        self.assertFalse(Payment.objects.exclude(last4__isnull=True).exclude(last4__regex=r'^[0-9]{4}$').exists())
        self.assertFalse(Profile.objects.exclude(email__endswith='example.test').exists())
        self.assertFalse(Order.objects.exclude(contact_email__endswith='example.test').exists())
        staff = Profile.objects.filter(account__account_type=ROLE_STAFF)
        self.assertFalse(staff.filter(Q(department='') | Q(job_title='')).exists())

    def test_printed_customer_login_has_orders_and_refund_history(self):
        # E2E D1: the printed customer had no orders, so the order and refund screens were empty
        output = seed()
        username = next(line.split()[-1] for line in output.splitlines() if line.strip().startswith('customer '))
        account = Account.objects.get(username=username, account_type=ROLE_CUSTOMER)
        self.assertTrue(Profile.objects.filter(account=account).exists())
        self.assertTrue(account.orders.filter(status=Order.Status.DELIVERED).exists())
        self.assertTrue(Refund.objects.filter(account=account).exists())
        # and a delivered order still inside the return window with no refund yet, to try one
        now = timezone.datetime.fromisoformat(NOW)
        self.assertTrue(account.orders.filter(status=Order.Status.DELIVERED, refunds__isnull=True,
                                              delivered_at__gte=now - timedelta(days=27)).exists())

    def test_refund_rows_follow_the_service_rules(self):
        seed()
        for refund in Refund.objects.prefetch_related('items__order_item'):
            items = list(refund.items.all())
            self.assertEqual(refund.amount, sum((i.amount for i in items), Decimal('0.00')))
            for item in items:
                self.assertEqual(item.amount, item.order_item.unit_price * item.quantity + item.tax_amount)
            self.assertEqual(refund.version, RefundEvent.objects.filter(refund=refund).count())
        refunded = (Refund.objects.filter(status='refunded').values('payment')
                    .annotate(s=Sum('amount')))
        for row in refunded:
            self.assertEqual(Payment.objects.get(pk=row['payment']).refunded_amount, row['s'])
        written_off = Refund.objects.filter(status='refunded', reason__in=['damaged', 'not_as_described'])
        for refund in written_off:
            other_restocks = Refund.objects.filter(
                order=refund.order, status='refunded').exclude(reason__in=['damaged', 'not_as_described'])
            if not other_restocks.exists():
                self.assertFalse(InventoryMovement.objects.filter(
                    reference_order=refund.order, reason='REFUND').exists())

    def test_reset_reports_a_default_account_skipped_for_a_weak_password(self):
        env = {'DEFAULT_ADMIN_USERNAME': 'rootadmin', 'DEFAULT_ADMIN_PASSWORD': 'password1',
               'DEFAULT_STAFF_USERNAME': '', 'DEFAULT_STAFF_PASSWORD': ''}
        with mock.patch.dict('os.environ', env):
            output = seed('--reset', '--i-know-this-is-dev')
        summary = output.split('Seeded in')[1]
        self.assertIn('default admin account "rootadmin" was NOT created', summary)
        self.assertFalse(Account.objects.filter(username='rootadmin').exists())

    def test_is_deterministic_for_a_seed(self):
        seed()
        first = self._fingerprint()
        seed('--reset', '--i-know-this-is-dev')
        self.assertEqual(self._fingerprint(), first)

    def _fingerprint(self):
        return (
            Order.objects.aggregate(s=Sum('total_amount'), n=Count('pk')),
            list(Order.objects.order_by('order_id').values_list('status', flat=True)),
            Refund.objects.aggregate(s=Sum('amount'), n=Count('pk')),
            DuplicateRefundFlag.objects.count(),
            list(Product.objects.order_by('sku').values_list('sku', 'stock_quantity')),
        )

    def test_refuses_a_database_that_already_has_orders(self):
        seed()
        with self.assertRaisesMessage(CommandError, '--reset'):
            seed()

    def test_reset_always_needs_the_explicit_flag(self):
        seed()
        before = self._fingerprint()
        with self.assertRaisesMessage(CommandError, '--i-know-this-is-dev'):
            seed('--reset')
        # DEBUG is on by default in settings, so it must not unlock --reset
        with override_settings(DEBUG=True), self.assertRaisesMessage(CommandError, '--i-know-this-is-dev'):
            seed('--reset')
        self.assertEqual(self._fingerprint(), before)

    def test_reset_names_the_database_and_signs_everyone_out(self):
        seed()
        Session.objects.create(session_key='k' * 32, session_data='x',
                               expire_date=timezone.now() + timedelta(days=1))
        output = seed('--reset', '--i-know-this-is-dev')
        self.assertIn(f"emptying database {connection.settings_dict['NAME']!r}", output)
        self.assertFalse(Session.objects.exists())

    def test_reseed_leaves_the_analytics_rollups_matching_the_new_data(self):
        # B-I1: the daily rollup job ran on the old data; a reseed must not leave its rows behind
        from analytics import rollups
        from analytics.models import DailyOrderRollup, DailyProductRollup, RollupState

        def rows():
            return (sorted(DailyOrderRollup.objects.values_list('day', 'ship_country', 'ship_region', 'paid',
                                                                'revenue', 'collected', 'declined', 'oos')),
                    sorted(DailyProductRollup.objects.values_list('day', 'ship_country', 'product_id', 'units',
                                                                  'revenue')))
        seed()
        rollups.refresh(rebuild=True)
        output = seed('--reset', '--i-know-this-is-dev', '--seed', '8')
        self.assertIn('analytics rollups rebuilt', output)
        after_reseed = rows()
        self.assertTrue(after_reseed[0] and after_reseed[1])
        self.assertEqual(RollupState.objects.get().last_day, timezone.localdate() - timedelta(days=1))
        rollups.refresh(rebuild=True)
        self.assertEqual(after_reseed, rows())

    def test_failed_verify_rolls_back_reset_and_seed(self):
        seed()
        before = self._fingerprint()
        accounts = list(Account.objects.order_by('pk').values_list('pk', 'username'))
        with mock.patch('core.management.commands.seed_business.verify',
                        return_value=[('forced_failure', 1)]):
            with self.assertRaisesMessage(CommandError, 'forced_failure'):
                seed('--reset', '--i-know-this-is-dev', '--seed', '8')
        self.assertEqual(self._fingerprint(), before)
        self.assertEqual(list(Account.objects.order_by('pk').values_list('pk', 'username')), accounts)

    def test_normal_writes_after_seeding_get_fresh_ids(self):
        seed()
        account = Account.objects.create(username='after.seed', password_hash='x')
        self.assertGreater(account.pk, Account.objects.exclude(pk=account.pk).order_by('-pk').first().pk)
        order = Order.objects.filter(status='DELIVERED', account__isnull=False).first()
        new_order = Order.objects.create(
            account=order.account, contact_name='x', contact_email='x@example.test',
            ship_line1='1 A St', ship_city='Halifax', ship_region='NS', ship_postal_code='B3H 1A1',
            ship_country='CA', bill_line1='1 A St', bill_city='Halifax', bill_region='NS',
            bill_postal_code='B3H 1A1', bill_country='CA', shipping_method='STANDARD',
            subtotal=Decimal('10.00'), shipping_cost=Decimal('12.00'), tax_amount=Decimal('3.08'),
            total_amount=Decimal('25.08'), checkout_token=uuid.uuid4(),
        )
        self.assertGreater(new_order.pk, 240)
        refund = Refund.objects.create(order=order, account=order.account, payment=order.confirmed_payment,
                                       amount=Decimal('1.00'), reason='other', idempotency_key=uuid.uuid4())
        self.assertGreater(refund.pk, Refund.objects.exclude(pk=refund.pk).order_by('-pk').first().pk)

    def test_staff_and_admins_get_their_own_password(self):
        # M3: a leaked customer password must not open the back office
        seed()
        for account in Account.objects.filter(account_type__in=[ROLE_STAFF, ROLE_ADMIN]):
            self.assertTrue(check_password(STAFF_PW, account.password_hash), account.username)
            self.assertFalse(check_password('dev-only-pw', account.password_hash), account.username)
        customer = Account.objects.filter(account_type=ROLE_CUSTOMER).first()
        self.assertTrue(check_password('dev-only-pw', customer.password_hash))
        self.assertFalse(check_password(STAFF_PW, customer.password_hash))

    def test_staff_password_is_required_distinct_and_strong(self):
        base = ['seed_business', '--scale', SCALE, '--password', 'dev-only-pw', '--now', NOW]
        for extra, message in (([], '--staff-password'),
                               (['--staff-password', 'dev-only-pw'], 'must differ'),
                               (['--staff-password', 'aaaa'], 'too weak')):
            with self.subTest(extra=extra), self.assertRaisesMessage(CommandError, message):
                call_command(*base, *extra, stdout=StringIO())
        self.assertFalse(Account.objects.exists())

    def test_default_seed_is_random_outside_tests_and_printed(self):
        command = 'core.management.commands.seed_business'
        with (mock.patch(f'{command}._running_tests', return_value=False),
              mock.patch(f'{command}.secrets.randbelow', return_value=4242)):
            output = StringIO()
            call_command('seed_business', '--scale', SCALE, '--password', 'dev-only-pw',
                         '--staff-password', STAFF_PW, '--now', NOW, stdout=output)
        self.assertIn('seed: 4242', output.getvalue())

    def test_refuses_a_large_scale_in_tests(self):
        with self.assertRaisesMessage(CommandError, 'scale'):
            call_command('seed_business', '--scale', '0.5', '--password', 'x', stdout=StringIO())

    def test_verify_fails_loudly_on_a_broken_invariant(self):
        seed()
        product = Product.objects.order_by('pk').first()
        Product.objects.filter(pk=product.pk).update(stock_quantity=product.stock_quantity + 1)
        failures = dict(verify())
        self.assertIn('stock_equals_movements', failures)
        with self.assertRaisesMessage(CommandError, 'stock_equals_movements'):
            call_command('seed_business', '--verify-only', stdout=StringIO())

    def test_verify_catches_a_confirmed_order_without_captured_payment(self):
        seed()
        order = Order.objects.filter(status='CONFIRMED').first()
        Payment.objects.filter(pk=order.confirmed_payment_id).update(status='DECLINED')
        self.assertIn('confirmed_orders_have_captured_payment', dict(verify()))
