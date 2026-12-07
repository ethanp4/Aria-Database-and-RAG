import logging
import uuid

from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_http_methods

from accounts.models import Profile
from accounts.permissions import current_account, customer_or_guest
from orders.models import Order
from products.display import card_subtitle, category_photos, popular_products, with_photos
from products.categories import NAV_CATEGORIES
from products.models import Category

from .forms import ContactForm, parse_order_reference
from .models import SupportMessage
from .ratelimit import hit as rate_limit_hit

logger = logging.getLogger(__name__)


COUNT_WORDS = {1: 'one', 2: 'two', 3: 'three', 4: 'four', 5: 'five', 6: 'six'}


# D-00 / M-00 Landing: hero, shop by category (a real photo per category), popular this week
# (photo, short subtitle, Add to cart). Same categories and order as the header menu.
def home_view(request):
    categories = list(Category.objects.order_by('position', 'name')[:NAV_CATEGORIES])
    photos = category_photos(categories)
    for category in categories:
        category.photo = photos[category.pk]
    popular = with_photos(popular_products(4))
    for product in popular:
        product.subtitle = card_subtitle(product)
    count = len(categories)
    return render(request, 'core/home.html', {
        'categories': categories,
        # the count in words, as in Figma's section heading ("Six categories")
        'categories_label': f'{COUNT_WORDS.get(count, count)} categor{"y" if count == 1 else "ies"}'.capitalize(),
        'popular': popular,
    })


# --- contact our dive staff (D-13) -----------------------------------------------------------

SENT_SESSION_KEY = 'support_sent'
MSG_RATE_LIMITED = ('You have sent several messages in a short time. Please wait an hour, '
                    'or email help@aria.example.')


def _sender_defaults(account):
    if account is None:
        return {}
    profile = Profile.objects.filter(account=account).first()
    if profile is None:
        return {'name': account.username}
    name = f'{profile.first_name or ""} {profile.last_name or ""}'.strip()
    return {'name': name or account.username, 'email': profile.email or ''}


# the order is linked only when it is the sender's own; otherwise only the typed text is kept
def _own_order(account, email, reference):
    order_id = parse_order_reference(reference)
    if order_id is None:
        return None
    if account is not None:
        return Order.objects.filter(pk=order_id, account=account).first()
    return Order.objects.filter(pk=order_id, account__isnull=True, contact_email__iexact=email).first()


# guests and customers; staff/admin use the console. One submission_key -> one message.
@customer_or_guest
@require_http_methods(['GET', 'POST'])
def contact_view(request):
    account = current_account(request)
    if request.method == 'POST':
        form = ContactForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            existing = SupportMessage.objects.filter(submission_key=data['submission_key']).first()
            if existing is not None:
                # a resubmitted form (double click, back + resend): same message, never a second one
                if existing.account_id != (account.pk if account else None):
                    raise Http404
                request.session[SENT_SESSION_KEY] = existing.pk
                return redirect('core:contact_sent')
            # guests per IP and session; signed-in senders per account (a new session doesn't reset it)
            allowed = (rate_limit_hit(request, 'contact_guest') if account is None
                       else rate_limit_hit(request, 'contact', [('a', account.pk)], client=False))
            if not allowed:
                form.add_error(None, MSG_RATE_LIMITED)
                return render(request, 'core/contact.html', {'form': form}, status=429)
            try:
                with transaction.atomic():
                    message = SupportMessage.objects.create(
                        account=account, name=data['name'], email=data['email'],
                        order=_own_order(account, data['email'], data['order_reference']),
                        order_reference=data['order_reference'], subject=data['subject'],
                        body=data['body'], submission_key=data['submission_key'],
                    )
            except IntegrityError:
                # the same key was inserted concurrently: show the message that won
                message = SupportMessage.objects.filter(submission_key=data['submission_key']).first()
                if message is None or message.account_id != (account.pk if account else None):
                    raise
            logger.info('support message created: message=%s account=%s',
                        message.pk, account.pk if account else None)
            request.session[SENT_SESSION_KEY] = message.pk
            return redirect('core:contact_sent')
    else:
        form = ContactForm(initial={**_sender_defaults(account), 'submission_key': uuid.uuid4()})
    return render(request, 'core/contact.html', {'form': form})


@customer_or_guest
@require_GET
def contact_sent_view(request):
    message_id = request.session.get(SENT_SESSION_KEY)
    account = current_account(request)
    message = SupportMessage.objects.filter(
        pk=message_id, account=account).first() if message_id else None
    if message is None:
        return redirect('core:contact')
    return render(request, 'core/contact.html', {'sent': message})


# H-05 Help page (Figma 2325:321): sizing, gear words, orders, and the routes to Ask Aria and staff.
# Guests and customers; staff/admin work in the console (no storefront help bar), so 403 here.
@customer_or_guest
@require_GET
def help_view(request):
    return render(request, 'core/help.html')
