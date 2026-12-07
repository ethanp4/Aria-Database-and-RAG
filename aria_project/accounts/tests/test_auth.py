from io import StringIO
from unittest.mock import patch

from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import Account
from accounts.tests.test_url_guards import django_admin_mounted


class SessionSecurityTests(TestCase):
    def setUp(self):
        cache.clear()
        Account.objects.create(username='diver', password_hash=make_password('secret-pass'))

    def start_anonymous_session(self):
        session = self.client.session
        session['visited'] = True
        session.save()
        return session.session_key

    def test_login_rotates_session_key(self):
        before = self.start_anonymous_session()

        self.client.post(reverse('accounts:login'), {'username': 'diver', 'password': 'secret-pass'})

        self.assertIn('account_id', self.client.session)
        self.assertNotEqual(self.client.session.session_key, before)

    def test_register_rotates_session_key(self):
        before = self.start_anonymous_session()

        self.client.post(reverse('accounts:register'), {
            'username': 'newbie',
            'password': 'Reef-Lantern-2048',
            'confirm_password': 'Reef-Lantern-2048',
        })

        self.assertIn('account_id', self.client.session)
        self.assertNotEqual(self.client.session.session_key, before)

    def test_logout_requires_post(self):
        self.client.post(reverse('accounts:login'), {'username': 'diver', 'password': 'secret-pass'})

        response = self.client.get(reverse('accounts:logout'))

        self.assertEqual(response.status_code, 405)
        self.assertIn('account_id', self.client.session)

    def test_logout_post_ends_session(self):
        self.client.post(reverse('accounts:login'), {'username': 'diver', 'password': 'secret-pass'})

        response = self.client.post(reverse('accounts:logout'))

        self.assertRedirects(response, reverse('accounts:login'))
        self.assertNotIn('account_id', self.client.session)


LIMITS = {'login': (3, 900), 'login_ip': (6, 900), 'login_user': (9, 900), 'register': (2, 3600)}


@override_settings(ARIA_RATE_LIMITS=LIMITS)
class LoginRateLimitTests(TestCase):
    """R13: failed sign-ins are limited per (IP, username) pair, per IP and loosely per username,
    checked before the password."""

    def setUp(self):
        cache.clear()
        Account.objects.create(username='diver', password_hash=make_password('secret-pass'))

    def fail(self, username='diver', ip='10.0.0.1'):
        return self.client.post(reverse('accounts:login'), {'username': username, 'password': 'wrong'},
                                REMOTE_ADDR=ip)

    def sign_in(self, ip, username='DIVER'):
        return self.client.post(reverse('accounts:login'),
                                {'username': username, 'password': 'secret-pass'}, REMOTE_ADDR=ip)

    def test_locks_the_ip_username_pair_even_with_the_right_password(self):
        for _ in range(3):
            self.fail()

        response = self.sign_in('10.0.0.1')

        self.assertEqual(response.status_code, 429)
        self.assertNotIn('account_id', self.client.session)
        # A-M11: neutral wording (the per-IP bucket may be what tripped, e.g. a shared office NAT)
        self.assertContains(response, 'Too many sign-in attempts from here or for this account. Wait 15 minutes or ask an admin to unlock.', status_code=429)

    def test_attacker_cannot_lock_the_real_user_out_from_another_ip(self):
        for _ in range(3):
            self.fail(ip='10.0.0.1')

        response = self.sign_in('10.0.0.2')

        self.assertEqual(response.status_code, 302)
        self.assertIn('account_id', self.client.session)

    def test_locks_an_ip_across_usernames(self):
        for n in range(6):
            self.fail(username=f'a{n}')

        response = self.sign_in('10.0.0.1')

        self.assertEqual(response.status_code, 429)
        self.assertNotIn('account_id', self.client.session)

    def test_locks_a_username_across_many_ips_at_the_loose_cap(self):
        for n in range(9):  # 9 different IPs, 1 failure each: no pair or IP limit is reached
            self.fail(ip=f'10.0.1.{n}')

        response = self.sign_in('10.0.2.1')

        self.assertEqual(response.status_code, 429)

    def test_a_username_below_the_loose_cap_still_signs_in(self):
        for n in range(8):
            self.fail(ip=f'10.0.1.{n}')

        self.assertEqual(self.sign_in('10.0.2.1').status_code, 302)

    def test_password_is_not_checked_while_limited(self):
        for _ in range(3):
            self.fail()
        with patch('accounts.views.check_password') as check:
            self.fail()
        check.assert_not_called()

    def test_successful_sign_ins_do_not_count(self):
        for _ in range(5):
            self.client.post(reverse('accounts:login'), {'username': 'diver', 'password': 'secret-pass'})
            self.client.post(reverse('accounts:logout'))

        response = self.client.post(reverse('accounts:login'), {'username': 'diver', 'password': 'secret-pass'})

        self.assertEqual(response.status_code, 302)

    def test_unknown_username_still_hashes_the_password(self):
        # L2: same work for unknown and known usernames, so timing does not reveal which exist
        with patch('accounts.views.check_password', return_value=False) as check:
            self.fail(username='nobody-here')
        check.assert_called_once()

    def test_register_is_limited_per_ip(self):
        def register(n):
            return self.client.post(reverse('accounts:register'), {
                'username': f'newbie{n}', 'password': 'Reef-Lantern-2048',
                'confirm_password': 'Reef-Lantern-2048',
            }, REMOTE_ADDR='10.0.0.7')

        register(1)
        self.client.post(reverse('accounts:logout'))
        register(2)
        self.client.post(reverse('accounts:logout'))
        response = register(3)

        self.assertEqual(response.status_code, 429)
        self.assertFalse(Account.objects.filter(username='newbie3').exists())

    def lock_pair(self, ip='10.0.0.1'):
        for _ in range(3):
            self.fail(ip=ip)
        self.assertEqual(self.sign_in(ip).status_code, 429)

    def test_clear_login_limits_by_username(self):
        self.lock_pair()
        call_command('clear_login_limits', '--username', 'Diver', stdout=StringIO())
        self.assertEqual(self.sign_in('10.0.0.1').status_code, 302)

    def test_clear_login_limits_by_ip(self):
        self.lock_pair()
        call_command('clear_login_limits', '--ip', '10.0.0.1', stdout=StringIO())
        self.assertEqual(self.sign_in('10.0.0.1').status_code, 302)

    def test_clear_login_limits_by_ip_matches_a_non_canonical_ipv6_client(self):
        noncanonical = '2001:DB8:0:0:0:0:0:1'
        self.lock_pair(noncanonical)
        call_command('clear_login_limits', '--ip', '2001:db8::1', stdout=StringIO())
        self.assertEqual(self.sign_in(noncanonical).status_code, 302)

    def test_clear_login_limits_ip_leaves_other_ips_locked(self):
        self.lock_pair('10.0.0.1')
        self.lock_pair('10.0.0.2')
        call_command('clear_login_limits', '--ip', '10.0.0.1', stdout=StringIO())
        self.assertEqual(self.sign_in('10.0.0.2').status_code, 429)

    def test_clear_login_limits_all(self):
        self.lock_pair('10.0.0.1')
        self.lock_pair('10.0.0.2')
        call_command('clear_login_limits', '--all', stdout=StringIO())
        self.assertEqual(self.sign_in('10.0.0.2').status_code, 302)

    def test_clear_login_limits_needs_a_target(self):
        with self.assertRaises(CommandError):
            call_command('clear_login_limits', stdout=StringIO())


@override_settings(ARIA_RATE_LIMITS={'login': (2, 900)})
class AdminLoginRateLimitTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_django_admin_login_failures_are_limited(self):
        with django_admin_mounted(True):
            url = reverse('admin:login')
            statuses = [self.client.post(url, {'username': 'root', 'password': 'nope'}).status_code
                        for _ in range(3)]
        self.assertEqual(statuses, [200, 200, 429])


class PasswordPolicyTests(TestCase):
    """M1: registration enforces settings.AUTH_PASSWORD_VALIDATORS."""

    def setUp(self):
        cache.clear()

    def register(self, username, password):
        return self.client.post(reverse('accounts:register'), {
            'username': username, 'password': password, 'confirm_password': password})

    def test_weak_passwords_are_rejected(self):
        for n, weak in enumerate(('aaaa', 'password123', '12345678901', 'short1!', 'reefdiver42x')):
            with self.subTest(password=weak):
                response = self.register('reefdiver42x' if weak == 'reefdiver42x' else f'diver{n}', weak)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(Account.objects.exists())
                self.assertTrue(response.context['form'].errors.get('password'))

    def test_strong_password_is_accepted(self):
        response = self.register('newdiver', 'Reef-Lantern-2048')
        self.assertRedirects(response, reverse('accounts:update_profile'), fetch_redirect_response=False)
        self.assertTrue(Account.objects.filter(username='newdiver').exists())
