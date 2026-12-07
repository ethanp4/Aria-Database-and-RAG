"""Email verification (security review L7; controller ruling 2026-12-07).

- A new or changed profile address goes into Profile.pending_email; its owner gets a signed link
  (TimestampSigner, ARIA_EMAIL_VERIFY_MAX_AGE_HOURS, default 72 h) naming the profile and the
  address. Opening it shows a Confirm button; the POST moves the address into Profile.email and
  stamps email_verified_at. A mail scanner that only GETs the link confirms nothing.
- The account works before verification. Order emails (orders/emails.py) for a signed-in
  customer go only to verified_email(account); refunds send no email today, and any that do must
  use the same function.
- Never reveal whether an address is registered: an address another profile already uses gets
  the same on-screen answer ("We sent a link to ..."), and its inbox gets a short notice instead
  of a link, so only the real owner learns anything. The unique slot is taken only at
  confirmation, by someone who proved they read that inbox.
- Sending is rate limited per account and IP (core/ratelimit.py scope 'email_verify'); mail
  errors are logged without the address and never fail the request.
"""
import logging

from django.conf import settings
from django.core import signing
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from core.ratelimit import hit as rate_limit_hit, is_limited

from .models import Profile

logger = logging.getLogger(__name__)

SALT = 'accounts.verify-email'

SENT, LIMITED = 'sent', 'limited'
VERIFIED, ALREADY, IN_USE, STALE = 'verified', 'already', 'in_use', 'stale'


def _signer():
    return signing.TimestampSigner(salt=SALT)


def make_token(profile, email):
    payload = signing.dumps({'p': profile.pk, 'e': email}, compress=True)
    return _signer().sign(payload)


def read_token(token):
    """(profile id, email) from a link token. Raises signing.SignatureExpired / BadSignature."""
    max_age = settings.ARIA_EMAIL_VERIFY_MAX_AGE_HOURS * 3600
    data = signing.loads(_signer().unsign(token, max_age=max_age))
    if not isinstance(data, dict) or not isinstance(data.get('p'), int) or not isinstance(data.get('e'), str):
        raise signing.BadSignature('unexpected payload')
    return data['p'], data['e']


def verified_email(account):
    """The account's confirmed address, or None: the only address account emails may go to."""
    profile = Profile.objects.filter(account=account).only('email', 'email_verified_at').first()
    if profile is None or not profile.email or profile.email_verified_at is None:
        return None
    return profile.email


def address_to_verify(profile):
    """The address waiting for confirmation (a pending change, else an unconfirmed current one)."""
    if profile.pending_email:
        return profile.pending_email
    if profile.email and profile.email_verified_at is None:
        return profile.email
    return None


def _in_use_by_another(profile, email):
    return Profile.objects.filter(email__iexact=email).exclude(pk=profile.pk).exists()


def _send(subject, template, email, context):
    try:
        send_mail(subject, render_to_string(template, context), None, [email])
    except Exception as exc:
        # no exc_info: SMTP errors can include the recipient address
        logger.error('Failed to send %s (%s)', template.rsplit('/', 1)[-1], type(exc).__name__)


def send_verification(request, profile):
    """Email the link (or, for an address another account uses, the notice). Returns SENT or
    LIMITED; the caller shows the same message for both outcomes of SENT."""
    email = address_to_verify(profile)
    if email is None:
        return None
    who = [('a', profile.account_id)]
    if is_limited(request, 'email_verify', who) or not rate_limit_hit(request, 'email_verify', who):
        return LIMITED
    if _in_use_by_another(profile, email):
        _send('Someone tried to use this address at Aria', 'accounts/email/address_in_use.txt', email, {})
    else:
        url = request.build_absolute_uri(reverse('accounts:verify_email', args=[make_token(profile, email)]))
        _send('Confirm your email address for Aria', 'accounts/email/verify.txt', email,
              {'url': url, 'hours': settings.ARIA_EMAIL_VERIFY_MAX_AGE_HOURS})
    return SENT


def set_email(profile, email):
    """Apply the address typed on the profile form. Returns True when a new address now waits for
    confirmation (the caller then sends the link)."""
    email = email.strip()
    current = (profile.email or '').lower()
    if email.lower() == current:
        profile.pending_email = ''  # back to the current address: cancel a pending change
        return False
    if email.lower() == profile.pending_email.lower():
        return False  # already waiting; Resend sends the link again
    profile.pending_email = email
    return True


def confirm(profile_id, email):
    """Apply a confirmed link. Returns VERIFIED, ALREADY, IN_USE or STALE."""
    with transaction.atomic():
        profile = Profile.objects.select_for_update().filter(pk=profile_id).first()
        if profile is None:
            return STALE
        if profile.email and profile.email.lower() == email.lower() and not profile.pending_email:
            if profile.email_verified_at is not None:
                return ALREADY
            profile.email_verified_at = timezone.now()
            profile.save(update_fields=['email_verified_at', 'updated_at'])
            return VERIFIED
        if not profile.pending_email or profile.pending_email.lower() != email.lower():
            return STALE  # superseded by a newer change, or already applied
        if _in_use_by_another(profile, email):
            return IN_USE
        profile.email = profile.pending_email
        profile.pending_email = ''
        profile.email_verified_at = timezone.now()
        try:
            with transaction.atomic():
                profile.save(update_fields=['email', 'pending_email', 'email_verified_at', 'updated_at'])
        except IntegrityError:  # another profile took it at the same moment
            return IN_USE
    return VERIFIED
