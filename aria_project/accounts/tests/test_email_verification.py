"""Security review L7: email verification.

- A new or changed profile email is pending until its owner opens the signed, expiring link.
- The account works before verification; order (and refund) emails go only to a verified address.
- The profile shows the status and a rate-limited Resend.
- Whether an address is registered is never revealed: an address another account uses gets the
  same on-screen answer, and its inbox gets a notice instead of a link.
"""
import base64
import re
import uuid
import zlib
from datetime import timedelta
from unittest import mock

from django.core import mail, signing
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts import verification
from accounts.models import Account, Profile
from orders.emails import send_order_confirmation
from orders.tests.test_models import make_order

PROFILE = reverse('accounts:update_profile')
RESEND = reverse('accounts:resend_verification')
DETAILS = {'first_name': 'Avery', 'last_name': 'Morgan', 'phone': ''}


def make_account(username):
    return Account.objects.create(username=username, password_hash='x')


def link_in(message):
    match = re.search(r'http://testserver(/verify-email/[^/\s]+/)', message.body)
    assert match, message.body
    return match.group(1)


class VerificationTestCase(TestCase):
    def setUp(self):
        cache.clear()  # verification emails are rate limited
        self.account = make_account('avery')
        self.sign_in(self.account)

    def sign_in(self, account):
        session = self.client.session
        session['account_id'] = account.account_id
        session['username'] = account.username
        session.save()

    def save_email(self, email, **extra):
        return self.client.post(PROFILE, {**DETAILS, 'email': email, **extra}, follow=True)


class NewEmailTests(VerificationTestCase):
    def test_first_email_is_pending_and_a_link_is_sent(self):
        response = self.save_email('avery@example.test')
        self.assertContains(response, 'We sent a link to avery@example.test')
        profile = Profile.objects.get(account=self.account)
        self.assertIsNone(profile.email)
        self.assertEqual(profile.pending_email, 'avery@example.test')
        self.assertIsNone(profile.email_verified_at)
        self.assertEqual([m.to for m in mail.outbox], [['avery@example.test']])
        self.assertIn('/verify-email/', mail.outbox[0].body)

    def test_profile_page_shows_unverified_with_resend(self):
        self.save_email('avery@example.test')
        page = self.client.get(PROFILE)
        self.assertContains(page, 'Not verified yet')
        self.assertContains(page, f'action="{RESEND}"')
        self.assertContains(page, 'value="avery@example.test"')

    def test_opening_the_link_shows_a_confirm_button_and_post_verifies(self):
        self.save_email('avery@example.test')
        url = link_in(mail.outbox[0])
        page = self.client.get(url)
        self.assertContains(page, 'avery@example.test')
        # which account the address will belong to (review fix 5)
        self.assertContains(page, 'Aria account <strong>avery</strong>')
        self.assertContains(page, 'method="post"')
        # GET alone (a mail scanner opening the link) changes nothing
        self.assertIsNone(Profile.objects.get(account=self.account).email_verified_at)
        response = self.client.post(url, follow=True)
        self.assertContains(response, 'Email address confirmed')
        profile = Profile.objects.get(account=self.account)
        self.assertEqual(profile.email, 'avery@example.test')
        self.assertEqual(profile.pending_email, '')
        self.assertIsNotNone(profile.email_verified_at)
        self.assertContains(self.client.get(PROFILE), 'Verified')

    def test_link_works_signed_out_and_on_another_device(self):
        self.save_email('avery@example.test')
        url = link_in(mail.outbox[0])
        self.client.post(reverse('accounts:logout'))
        self.client.post(url)
        self.assertIsNotNone(Profile.objects.get(account=self.account).email_verified_at)

    def test_expired_tampered_and_superseded_links_do_nothing(self):
        self.save_email('first@example.test')
        first = link_in(mail.outbox[0])
        self.save_email('second@example.test')
        # superseded by the newer address
        self.assertEqual(self.client.post(first).status_code, 400)
        second = link_in(mail.outbox[1])
        self.assertEqual(self.client.post(second[:-3] + 'xx/').status_code, 400)  # tampered
        later = timezone.now() + timedelta(hours=73)
        with mock.patch('django.core.signing.time.time', return_value=later.timestamp()):
            self.assertEqual(self.client.post(second).status_code, 400)  # expired
        self.assertIsNone(Profile.objects.get(account=self.account).email)

    def test_account_works_before_verification(self):
        self.save_email('avery@example.test')
        self.assertEqual(self.client.get(reverse('orders:history')).status_code, 200)
        self.assertEqual(self.client.get(reverse('accounts:address_list')).status_code, 200)


class ChangeEmailTests(VerificationTestCase):
    def setUp(self):
        super().setUp()
        Profile.objects.create(account=self.account, email='old@example.test',
                               email_verified_at=timezone.now(), **DETAILS)

    def test_change_keeps_the_verified_address_until_the_new_one_is_confirmed(self):
        self.save_email('new@example.test')
        profile = Profile.objects.get(account=self.account)
        self.assertEqual((profile.email, profile.pending_email), ('old@example.test', 'new@example.test'))
        self.assertEqual(verification.verified_email(self.account), 'old@example.test')
        self.client.post(link_in(mail.outbox[0]))
        profile.refresh_from_db()
        self.assertEqual((profile.email, profile.pending_email), ('new@example.test', ''))
        self.assertEqual(verification.verified_email(self.account), 'new@example.test')

    def test_saving_other_details_sends_nothing(self):
        self.client.post(PROFILE, {**DETAILS, 'first_name': 'Ari', 'email': 'OLD@example.test'})
        self.assertEqual(mail.outbox, [])
        profile = Profile.objects.get(account=self.account)
        self.assertEqual(profile.first_name, 'Ari')
        self.assertIsNotNone(profile.email_verified_at)

    def test_going_back_to_the_current_address_cancels_the_pending_change(self):
        self.save_email('new@example.test')
        self.save_email('old@example.test')
        profile = Profile.objects.get(account=self.account)
        self.assertEqual(profile.pending_email, '')
        self.assertEqual(len(mail.outbox), 1)


class NoEnumerationTests(VerificationTestCase):
    def setUp(self):
        super().setUp()
        other = make_account('owner')
        Profile.objects.create(account=other, email='taken@example.test', email_verified_at=timezone.now())

    def test_an_address_in_use_gets_the_same_answer(self):
        taken = self.save_email('Taken@Example.test')
        cache.clear()
        mail.outbox = []
        fresh_account = make_account('fresh')
        self.sign_in(fresh_account)
        free = self.save_email('free@example.test')
        for response, email in ((taken, 'Taken@Example.test'), (free, 'free@example.test')):
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, f'We sent a link to {email}')
            self.assertNotContains(response, 'already')
            self.assertNotContains(response, 'in use')

    def test_the_owner_gets_a_notice_not_a_link(self):
        self.save_email('taken@example.test')
        self.assertEqual(len(mail.outbox), 1)
        notice = mail.outbox[0]
        self.assertEqual(notice.to, ['taken@example.test'])
        self.assertNotIn('/verify-email/', notice.body)
        self.assertIn('nothing has changed', notice.body)
        profile = Profile.objects.get(account=self.account)
        self.assertIsNone(profile.email)
        self.assertEqual(profile.pending_email, 'taken@example.test')

    def test_a_forged_link_for_a_taken_address_cannot_steal_it(self):
        self.save_email('taken@example.test')
        profile = Profile.objects.get(account=self.account)
        # even a valid token (only the inbox owner could have one) never moves the address
        token = verification.make_token(profile, 'taken@example.test')
        response = self.client.post(reverse('accounts:verify_email', args=[token]), follow=True)
        self.assertContains(response, 'already used by another Aria account')
        self.assertEqual(Profile.objects.get(email='taken@example.test').account.username, 'owner')

    def test_profile_form_never_says_an_address_is_registered(self):
        # the taken address is accepted like any other: no form error, no "already exists"
        response = self.client.post(PROFILE, {**DETAILS, 'email': 'taken@example.test'})
        self.assertRedirects(response, reverse('products:browse'), fetch_redirect_response=False)
        page = self.client.get(PROFILE)
        self.assertNotContains(page, 'already exists')
        self.assertNotContains(page, 'already used')
        # a malformed address is the only email error the form gives
        response = self.client.post(PROFILE, {**DETAILS, 'email': 'not-an-email'})
        self.assertContains(response, 'Enter a valid email address')
        self.assertNotContains(response, 'already exists')


class ResendTests(VerificationTestCase):
    def test_resend_sends_a_new_link(self):
        self.save_email('avery@example.test')
        response = self.client.post(RESEND, follow=True)
        self.assertContains(response, 'We sent a link to avery@example.test')
        self.assertEqual(len(mail.outbox), 2)

    def test_resend_for_a_legacy_unverified_address(self):
        Profile.objects.create(account=self.account, email='legacy@example.test', **DETAILS)
        self.client.post(RESEND)
        self.assertEqual([m.to for m in mail.outbox], [['legacy@example.test']])
        self.client.post(link_in(mail.outbox[0]))
        self.assertEqual(verification.verified_email(self.account), 'legacy@example.test')

    @override_settings(ARIA_RATE_LIMITS={'email_verify': (2, 3600)})
    def test_resend_is_rate_limited(self):
        self.save_email('avery@example.test')
        self.client.post(RESEND)
        response = self.client.post(RESEND, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'try again in an hour')
        self.assertEqual(len(mail.outbox), 2)

    def test_resend_needs_sign_in_and_post(self):
        self.assertEqual(self.client.get(RESEND).status_code, 405)
        self.client.post(reverse('accounts:logout'))
        self.assertRedirects(self.client.post(RESEND), reverse('accounts:login'), fetch_redirect_response=False)

    def test_nothing_to_verify(self):
        Profile.objects.create(account=self.account, email='done@example.test', email_verified_at=timezone.now())
        response = self.client.post(RESEND, follow=True)
        self.assertContains(response, 'already verified')
        self.assertEqual(mail.outbox, [])


class TokenTests(TestCase):
    def test_token_is_signed_and_bound_to_profile_and_address(self):
        profile = Profile.objects.create(account=make_account('t'), email='a@example.test')
        token = verification.make_token(profile, 'a@example.test')
        self.assertEqual(verification.read_token(token),
                         (profile.pk, verification.address_digest('a@example.test')))
        with self.assertRaises(signing.BadSignature):
            verification.read_token(token.replace(token[-4:], 'AAAA'))

    def test_token_does_not_carry_the_address(self):
        # review fix 1a: the token sits in URLs (access logs, 400 warnings); signed is not secret
        profile = Profile.objects.create(account=make_account('t2'), email='private.person@example.test')
        token = verification.make_token(profile, 'private.person@example.test')
        payload = token.split(':')[0]
        compressed = payload.startswith('.')
        raw = base64.urlsafe_b64decode(payload.lstrip('.') + '=' * (-len(payload.lstrip('.')) % 4))
        if compressed:
            raw = zlib.decompress(raw)
        self.assertNotIn(b'private.person', raw)
        self.assertNotIn(b'example.test', raw)
        self.assertNotIn('private', token)

    def test_digest_is_case_insensitive_and_keyed(self):
        self.assertEqual(verification.address_digest('A@Example.TEST'), verification.address_digest('a@example.test'))
        self.assertNotEqual(verification.address_digest('a@example.test'), verification.address_digest('b@example.test'))


class OrderEmailGateTests(TestCase):
    """Order emails for a signed-in customer go to their verified address only."""

    def order_for(self, account):
        return make_order(account=account, contact_email='whatever@example.test', checkout_token=uuid.uuid4())

    def test_verified_customer_gets_the_email_at_the_verified_address(self):
        account = make_account('v')
        Profile.objects.create(account=account, email='v@example.test', email_verified_at=timezone.now())
        send_order_confirmation(self.order_for(account), 'http://testserver/x')
        self.assertEqual([m.to for m in mail.outbox], [['v@example.test']])

    def test_unverified_customer_gets_no_email(self):
        account = make_account('u')
        Profile.objects.create(account=account, email='u@example.test')
        send_order_confirmation(self.order_for(account), 'http://testserver/x')
        self.assertEqual(mail.outbox, [])

    def test_guest_orders_still_email_the_checkout_address(self):
        send_order_confirmation(make_order(contact_email='guest@example.test'), 'http://testserver/x')
        self.assertEqual([m.to for m in mail.outbox], [['guest@example.test']])
