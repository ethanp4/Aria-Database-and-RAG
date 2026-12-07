import functools
import secrets

from django.contrib import messages
from django.contrib.auth.hashers import check_password, make_password
from django.core import signing
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods, require_POST

from . import verification
from .forms import AddressForm, LoginForm, ProfileEditForm, RegisterForm
from .middleware import start_clock
from .models import ROLE_ADMIN, ROLE_STAFF, Account, Address, Profile
from .permissions import current_account, login_required
from core.ratelimit import hit as rate_limit_hit, is_limited, login_failed, login_limited

# neutral: any of the three sign-in buckets (this IP + username, this IP, this username) may have
# tripped, and it must not reveal which (docs/deploy.md, "Sign-in lockouts")
MSG_LOGIN_LIMITED = 'Too many sign-in attempts from here or for this account. Wait 15 minutes or ask an admin to unlock.'
MSG_REGISTER_LIMITED = 'Too many new accounts from this network. Please try again in an hour.'
MSG_VERIFY_LIMITED = ("We've sent several confirmation emails already. Your details are saved; "
                      'use Resend on your profile to try again in an hour.')


@functools.cache
def _dummy_hash():
    """A real hash to check unknown usernames against, so they cost as much as known ones."""
    return make_password(secrets.token_urlsafe(16))


def register_view(request):
    if request.method == 'POST':
        form = RegisterForm(request.POST)
        if is_limited(request, 'register') or not rate_limit_hit(request, 'register'):
            messages.error(request, MSG_REGISTER_LIMITED)
            return render(request, 'accounts/auth.html', {'form': form, 'page_title': 'Register'}, status=429)
        if form.is_valid():
            data = form.cleaned_data
            Account.objects.create(
                username=data['username'],
                password_hash=make_password(data['password']),
            )
            messages.success(request, 'Login created. Please finish your profile.')

            account = Account.objects.get(username=data['username'])
            request.session.cycle_key()  # new session id on login (prevents session fixation)
            request.session['account_id'] = account.account_id
            request.session['username'] = account.username

            return redirect('accounts:update_profile')
    else:
        form = RegisterForm()

    return render(request, 'accounts/auth.html', {'form': form, 'page_title': 'Register'})

def login_view(request):
    if request.method == 'POST':
        form = LoginForm(request.POST)
        if form.is_valid():
            username = form.cleaned_data['username'].lower()
            password = form.cleaned_data['password']
            # checked before the password, so a locked username can't be guessed at all
            if login_limited(request, username):
                messages.error(request, MSG_LOGIN_LIMITED)
                return render(request, 'accounts/auth.html', {'form': form, 'page_title': 'Log in'}, status=429)

            try:
                account = Account.objects.get(username=username)
            except Account.DoesNotExist:
                account = None

            if account is None:
                check_password(password, _dummy_hash())  # equal timing for unknown usernames
            if account and check_password(password, account.password_hash):
                request.session.cycle_key()  # new session id on login (prevents session fixation)
                request.session['account_id'] = account.account_id
                request.session['username'] = account.username
                messages.success(request, f'Welcome back, {account.username}.')
                # staff and admin land on the back-office console; customers keep shopping
                if account.account_type in (ROLE_STAFF, ROLE_ADMIN):
                    start_clock(request)  # back-office idle timeout (accounts/middleware.py)
                    return redirect('console:home')
                return redirect('products:browse')
            else:
                login_failed(request, username)
                messages.error(request, 'Invalid username or password.')
    else:
        form = LoginForm()

    return render(request, 'accounts/auth.html', {'form': form, 'page_title': 'Log in'})

def _verification_message(request, outcome, email):
    # the same words whether or not another account uses the address (never reveal it)
    if outcome == verification.SENT:
        messages.info(request, f"We sent a link to {email}. Open it to confirm the address; until then "
                               "we don't send order emails to it.")
    elif outcome == verification.LIMITED:
        messages.warning(request, MSG_VERIFY_LIMITED)


#profile row is only created on the first valid submit. A new email address waits in
#pending_email until confirmed (accounts/verification.py); the account works meanwhile.
@login_required
def update_profile(request):
    account = current_account(request)
    profile = Profile.objects.filter(account=account).first()

    if request.method == 'POST':
        form = ProfileEditForm(request.POST, instance=profile)
        if form.is_valid():
            with transaction.atomic():
                profile = form.save(commit=False)
                profile.account = account
                if profile.pk is None:
                    profile.email = None  # set only by confirming the link
                needs_link = verification.set_email(profile, form.cleaned_data['email'])
                profile.save()
            messages.success(request, 'Profile updated.')
            if needs_link:
                _verification_message(request, verification.send_verification(request, profile),
                                      profile.pending_email)
            return redirect('products:browse')
    else:
        form = ProfileEditForm(instance=profile)

    return render(request, 'accounts/auth.html', {
        'form': form, 'page_title': "Create profile", 'email_profile': profile,
    })


@login_required
@require_POST
def resend_verification(request):
    profile = Profile.objects.filter(account=current_account(request)).first()
    if profile is None:
        messages.info(request, 'Add your email address first.')
    elif verification.address_to_verify(profile) is None:
        messages.info(request, 'Your email address is already verified.')
    else:
        _verification_message(request, verification.send_verification(request, profile),
                               verification.address_to_verify(profile))
    return redirect('accounts:update_profile')


# the link from the verification email; public (it may be opened signed out or on another device).
# GET only shows the address, the account it belongs to and a Confirm button, so a mail scanner
# opening it confirms nothing. The token carries a hash of the address, never the address.
@require_http_methods(['GET', 'POST'])
def verify_email(request, token):
    try:
        profile_id, digest = verification.read_token(token)
    except signing.BadSignature:  # includes SignatureExpired
        return render(request, 'accounts/verify_email.html', {'state': 'invalid'}, status=400)
    if request.method == 'GET':
        target = verification.link_target(profile_id, digest)
        if target is None:
            return render(request, 'accounts/verify_email.html', {'state': 'invalid'}, status=400)
        profile, email = target
        return render(request, 'accounts/verify_email.html', {
            'state': 'confirm', 'email': email, 'username': profile.account.username,
        })
    outcome, email = verification.confirm(profile_id, digest)
    if outcome in (verification.VERIFIED, verification.ALREADY):
        messages.success(request, f'Email address confirmed: {email}.')
        return redirect('accounts:update_profile' if current_account(request) else 'accounts:login')
    if outcome == verification.IN_USE:
        # only someone who opened a link sent to this inbox gets here: telling them is safe
        return render(request, 'accounts/verify_email.html', {'state': 'in_use', 'email': email})
    return render(request, 'accounts/verify_email.html', {'state': 'invalid'}, status=400)


@require_POST
def logout_view(request):
    request.session.flush()
    messages.success(request, 'You have been logged out.')
    return redirect('accounts:login')


#saves an address for the account; a new default replaces the old default of the same type
def save_address(account, form):
    with transaction.atomic():
        # lock the owner so concurrent saves for one account run one at a time
        Account.objects.select_for_update().get(pk=account.pk)
        address = form.save(commit=False)
        address.account = account
        if address.is_default:
            Address.objects.filter(
                account=account,
                address_type=address.address_type,
                is_default=True,
            ).exclude(pk=address.pk).update(is_default=False)
        address.save()
    return address


@login_required
def address_list(request):
    addresses = Address.objects.filter(account=current_account(request)).order_by('address_type', '-is_default', 'address_id')
    return render(request, 'accounts/address_list.html', {'addresses': addresses})


@login_required
def address_create(request):
    if request.method == 'POST':
        form = AddressForm(request.POST)
        if form.is_valid():
            save_address(current_account(request), form)
            messages.success(request, 'Address added.')
            return redirect('accounts:address_list')
    else:
        form = AddressForm()

    return render(request, 'accounts/address_form.html', {'form': form, 'page_title': 'Add address'})


@login_required
def address_edit(request, address_id):
    address = get_object_or_404(Address, address_id=address_id, account=current_account(request))
    if request.method == 'POST':
        form = AddressForm(request.POST, instance=address)
        if form.is_valid():
            save_address(current_account(request), form)
            messages.success(request, 'Address updated.')
            return redirect('accounts:address_list')
    else:
        form = AddressForm(instance=address)

    return render(request, 'accounts/address_form.html', {'form': form, 'page_title': 'Edit address'})


@login_required
@require_POST
def address_delete(request, address_id):
    address = get_object_or_404(Address, address_id=address_id, account=current_account(request))
    address.delete()
    messages.success(request, 'Address removed.')
    return redirect('accounts:address_list')
