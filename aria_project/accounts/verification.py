"""Email verification (security review L7; controller ruling 2026-12-07).

- A new or changed profile address goes into Profile.pending_email; its owner gets a signed link
  (TimestampSigner, ARIA_EMAIL_VERIFY_MAX_AGE_HOURS, default 72 h) naming the profile and a
  keyed hash of the address (never the address itself: the token sits in URLs and logs, and
  core/logredact.py strips it from logs as well). Opening it shows a Confirm button naming the
  address and the account; the POST moves the address into Profile.email and stamps
  email_verified_at. A mail scanner that only GETs the link confirms nothing.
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
from django.utils.crypto import salted_hmac

from core.ratelimit import hit as rate_limit_hit, is_limited

from .models import Profile

logger = logging.getLogger(__name__)

SALT = 'accounts.verify-email'

SENT, LIMITED = 'sent', 'limited'
VERIFIED, ALREADY, IN_USE, STALE = 'verified', 'already', 'in_use', 'stale'


def address_digest(email):
    """A short keyed hash of an address (case-insensitive): what a link token carries instead of
    the address, so a token in a URL or log never reveals it."""
    return salted_hmac(SALT + '.address', (email or '').strip().lower()).hexdigest()[:24]


def make_token(profile, email):
    return signing.TimestampSigner(salt=SALT).sign_object(
        {'p': profile.pk, 'h': address_digest(email)}, compress=True)


def read_token(token):
    """(profile id, address digest) from a link token. Raises signing.SignatureExpired / BadSignature."""
    max_age = settings.ARIA_EMAIL_VERIFY_MAX_AGE_HOURS * 3600
    data = signing.TimestampSigner(salt=SALT).unsign_object(token, max_age=max_age)
    if not isinstance(data, dict) or not isinstance(data.get('p'), int) or not isinstance(data.get('h'), str):
        raise signing.BadSignature('unexpected payload')
    return data['p'], data['h']


def _matching_address(profile, digest):
    """The profile's address the link was sent to: its pending change, else its unconfirmed (or
    already confirmed) current address; None when the link no longer matches either."""
    if profile.pending_email:
        return profile.pending_email if address_digest(profile.pending_email) == digest else None
    if profile.email and address_digest(profile.email) == digest:
        return profile.email
    return None


def link_target(profile_id, digest):
    """(profile, address) a valid link points at, or None when it is out of date."""
    profile = Profile.objects.select_related('account').filter(pk=profile_id).first()
    if profile is None:
        return None
    email = _matching_address(profile, digest)
    return (profile, email) if email else None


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


def confirm(profile_id, digest):
    """Apply a confirmed link (profile id + address digest from read_token). Returns
    (outcome, address): VERIFIED, ALREADY, IN_USE or STALE (address None when STALE)."""
    with transaction.atomic():
        profile = Profile.objects.select_for_update().filter(pk=profile_id).first()
        email = _matching_address(profile, digest) if profile is not None else None
        if email is None:
            return STALE, None  # superseded by a newer change, or the profile is gone
        if not profile.pending_email:
            if profile.email_verified_at is not None:
                return ALREADY, email
            profile.email_verified_at = timezone.now()
            profile.save(update_fields=['email_verified_at', 'updated_at'])
            return VERIFIED, email
        if _in_use_by_another(profile, email):
            return IN_USE, email
        profile.email = profile.pending_email
        profile.pending_email = ''
        profile.email_verified_at = timezone.now()
        try:
            with transaction.atomic():
                profile.save(update_fields=['email', 'pending_email', 'email_verified_at', 'updated_at'])
        except IntegrityError:  # another profile took it at the same moment
            return IN_USE, email
    return VERIFIED, email
