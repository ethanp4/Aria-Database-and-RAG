from io import StringIO
from unittest.mock import patch

from django.contrib.auth.hashers import check_password, make_password
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from accounts.models import ROLE_ADMIN, ROLE_CUSTOMER, ROLE_STAFF, Account, Profile


DEFAULT_ENV = {
    'DEFAULT_ADMIN_USERNAME': 'Test_Admin',
    'DEFAULT_ADMIN_PASSWORD': 'Coral-Admin-Key-58',
    'DEFAULT_ADMIN_EMAIL': 'test.admin@example.test',
    'DEFAULT_STAFF_USERNAME': 'test_staff',
    'DEFAULT_STAFF_PASSWORD': 'Kelp-Staff-Key-31',
    'DEFAULT_STAFF_EMAIL': 'test.staff@example.test',
}


#blank out any real DEFAULT_* values from .env so only the test's values are used
def run_command(env):
    err = StringIO()
    with patch.dict('os.environ', {**dict.fromkeys(DEFAULT_ENV, ''), **env}):
        call_command('create_default_accounts', stdout=StringIO(), stderr=err)
    return err.getvalue()


class CreateDefaultAccountsTests(TestCase):
    def test_creates_admin_and_staff_with_roles(self):
        run_command(DEFAULT_ENV)

        admin = Account.objects.get(username='test_admin')
        staff = Account.objects.get(username='test_staff')
        self.assertEqual(admin.account_type, ROLE_ADMIN)
        self.assertEqual(staff.account_type, ROLE_STAFF)
        self.assertTrue(check_password('Coral-Admin-Key-58', admin.password_hash))
        self.assertTrue(check_password('Kelp-Staff-Key-31', staff.password_hash))
        self.assertEqual(admin.profile.email, 'test.admin@example.test')

    def test_running_twice_does_not_duplicate_or_reset_password(self):
        run_command(DEFAULT_ENV)
        run_command({**DEFAULT_ENV, 'DEFAULT_ADMIN_PASSWORD': 'Changed-Pass-Key-77'})

        self.assertEqual(Account.objects.count(), 2)
        self.assertEqual(Profile.objects.count(), 2)
        admin = Account.objects.get(username='test_admin')
        self.assertTrue(check_password('Coral-Admin-Key-58', admin.password_hash))

    def test_skips_accounts_missing_from_env(self):
        run_command({})

        self.assertFalse(Account.objects.exists())

    def test_does_not_promote_existing_account(self):
        Account.objects.create(
            username='test_admin',
            password_hash=make_password('customer-pass'),
            account_type=ROLE_CUSTOMER,
        )

        run_command(DEFAULT_ENV)

        account = Account.objects.get(username='test_admin')
        self.assertEqual(account.account_type, ROLE_CUSTOMER)
        self.assertTrue(check_password('customer-pass', account.password_hash))

    def test_weak_password_is_refused(self):
        for weak in ('aaaa', 'password1', '1234567890', 'test_admin1'):
            with self.subTest(password=weak):
                errors = run_command({**DEFAULT_ENV, 'DEFAULT_ADMIN_PASSWORD': weak})
                self.assertFalse(Account.objects.filter(username='test_admin').exists())
                self.assertIn('Refusing to create default admin account', errors)
        # the staff account with a strong password is still created
        self.assertTrue(Account.objects.filter(username='test_staff').exists())

    def test_weak_password_warning_is_also_on_stdout(self):
        out = StringIO()
        with patch.dict('os.environ', {**dict.fromkeys(DEFAULT_ENV, ''), **DEFAULT_ENV,
                                       'DEFAULT_ADMIN_PASSWORD': 'password1'}):
            call_command('create_default_accounts', stdout=out, stderr=StringIO())
        self.assertIn('WARNING: Refusing to create default admin account', out.getvalue())
        self.assertIn('NOT created', out.getvalue())

    def test_default_admin_can_log_in(self):
        run_command(DEFAULT_ENV)

        self.client.post(reverse('accounts:login'), {'username': 'test_admin', 'password': 'Coral-Admin-Key-58'})

        self.assertEqual(
            self.client.session.get('account_id'),
            Account.objects.get(username='test_admin').account_id,
        )
