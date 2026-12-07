"""Staff/admin order screens in the back-office console (Figma Data Screen: Orders 2199:673 /
2201:724, Order detail 2200:711 / 2201:954).

Lists are bounded pages with a capped count (never a full COUNT(*)), one query per page for
the rows (+ a prefetch for their refunds). Payment details are masked (brand + last 4).
"""
import re
from datetime import datetime, time, timedelta

from django.contrib import messages
from django.db.models import Count, Q, Sum
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.models import ROLE_ADMIN, ROLE_STAFF, Account, Profile
from accounts.permissions import current_account, role_required
from orders.forms import MarkShippedForm, StaffOrderFilterForm
from orders.models import Order
from orders.services import InvalidTransition, mark_shipped
from orders.views import _order_context, _order_queryset
from payments.models import Payment
from refunds.console import MAX_PAGES, capped_count, customer_name, page_of
from refunds.models import Refund, RefundEvent

PER_PAGE = 50
ACCOUNT_MATCH_CAP = 2000
_ORDER_NUMBER = re.compile(r'^\s*(?:AR[\s-]*)?0*(\d{1,12})\s*$', re.IGNORECASE)
OPEN_REFUND = (Refund.Status.REQUESTED, Refund.Status.APPROVED)


def _day_start(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def _matching_accounts(text):
    """Accounts whose username is `text` or whose profile first/last name is one of its words
    (case-insensitive). None when more than ACCOUNT_MATCH_CAP match (then the caller filters with
    a subquery instead of a list of ids)."""
    names = Q()
    for word in text.split()[:3]:
        names |= Q(first_name__iexact=word) | Q(last_name__iexact=word)
    # usernames are stored lowercase (register, login and the seeders lowercase them): unique index
    ids = set(Account.objects.filter(username=text.lower()).values_list('pk', flat=True))
    if names:
        ids |= set(Profile.objects.filter(names).values_list('account_id', flat=True)[:ACCOUNT_MATCH_CAP + 1])
    return None if len(ids) > ACCOUNT_MATCH_CAP else ids


def _search(orders, text):
    """AR-000123 / 123 -> that order; otherwise contact email or name, username, profile name.

    Every condition is on orders itself (trigram indexes on the contact columns, the account
    index for the account ids), so Postgres combines index scans instead of joining every order
    to its account and profile (EXPLAIN on 120k orders: 0.4-2.4 s before, see
    docs/performance-and-scale.md)."""
    match = _ORDER_NUMBER.match(text)
    if match:
        return orders.filter(pk=int(match.group(1)))
    q = Q(contact_email__icontains=text) | Q(contact_name__icontains=text)
    ids = _matching_accounts(text)
    if ids is None:  # a very common name: a subquery, the newest-first scan finds a page quickly
        names = Q(username=text.lower())
        for word in text.split()[:3]:
            names |= Q(profile__first_name__iexact=word) | Q(profile__last_name__iexact=word)
        q |= Q(account_id__in=Account.objects.filter(names).values('pk'))
    elif ids:
        q |= Q(account_id__in=ids)
    return orders.filter(q)


def _payment_filter(orders, value):
    if value == 'paid':
        return orders.filter(confirmed_payment__status__in=[Payment.Status.CAPTURED, Payment.Status.AUTHORIZED],
                             confirmed_payment__refunded_amount=0)
    if value == 'refunded':
        return orders.filter(confirmed_payment__refunded_amount__gt=0)
    if value == 'pending':
        return orders.filter(status=Order.Status.PENDING_PAYMENT)
    if value == 'failed':
        return orders.filter(status=Order.Status.PAYMENT_FAILED)
    return orders


def payment_label(order):
    """(label, tone) for lists: Paid / Part refunded / Refunded / Processing / Failed."""
    payment = order.confirmed_payment
    if payment is not None:
        if payment.refunded_amount and payment.refunded_amount >= payment.amount:
            return 'Refunded', 'neutral'
        if payment.refunded_amount:
            return 'Part refunded', 'info'
        return 'Paid', 'success'
    if order.status == Order.Status.PENDING_PAYMENT:
        return 'Processing', 'warning'
    if order.status == Order.Status.PAYMENT_FAILED:
        return 'Failed', 'error'
    return 'Not charged', 'neutral'


def _render_detail(request, order, ship_form=None, status=200):
    context = _order_context(order)
    if order.status == Order.Status.CONFIRMED:
        context['ship_form'] = ship_form or MarkShippedForm()
    refunds = sorted(order.refunds.all(), key=lambda r: (r.created_at, r.refund_id), reverse=True)
    context['refunds'] = refunds
    context['open_refund'] = next((r for r in refunds if r.status in OPEN_REFUND), None)
    context['customer'] = customer_name(order)
    context['payment_label'] = payment_label(order)
    # bounded customer history and the refund timeline on this order
    if order.account_id:
        mine = Order.objects.filter(account_id=order.account_id)
        agg = mine.aggregate(n=Count('pk'), total=Sum('total_amount'))
        context['history'] = {
            'orders': agg['n'], 'total': agg['total'] or 0,
            'recent': list(mine.order_by('-created_at', '-order_id')[:5]),
            'refunds': Refund.objects.filter(account_id=order.account_id).count(),
        }
    context['events'] = list(RefundEvent.objects.filter(refund__order=order).select_related('actor', 'refund')
                             .order_by('-at', '-event_id')[:20])
    return render(request, 'orders/staff_detail.html', context, status=status)


def _staff_order(order_id):
    return get_object_or_404(
        _order_queryset().select_related('account__profile')
        .prefetch_related('items__product', 'refunds'), pk=order_id)


def _page_number(request):
    try:
        return min(max(int(request.GET.get('page', 1)), 1), MAX_PAGES)
    except ValueError:
        return 1


@role_required(ROLE_STAFF, ROLE_ADMIN)
def staff_list_view(request):
    form = StaffOrderFilterForm(request.GET)
    orders = Order.objects.select_related('account__profile', 'confirmed_payment').order_by('-created_at', '-order_id')
    if form.is_valid():
        data = form.cleaned_data
        if data['q'].strip():
            orders = _search(orders, data['q'].strip())
        if data['status']:
            orders = orders.filter(status=data['status'])
        orders = _payment_filter(orders, data['payment'])
        # range bounds on created_at itself so the index stays usable
        if data['date_from']:
            orders = orders.filter(created_at__gte=_day_start(data['date_from']))
        if data['date_to']:
            orders = orders.filter(created_at__lt=_day_start(data['date_to'] + timedelta(days=1)))
    page = _page_number(request)
    rows, more = page_of(orders.prefetch_related('items', 'refunds'), page, PER_PAGE)
    for order in rows:
        order.customer = customer_name(order)
        order.payment_label, order.payment_tone = payment_label(order)
        order.item_count = sum(item.quantity for item in order.items.all())
        refunds = sorted(order.refunds.all(), key=lambda r: (r.created_at, r.refund_id), reverse=True)
        order.latest_refund = refunds[0] if refunds else None
    total, capped = capped_count(orders)
    params = request.GET.copy()
    params.pop('page', None)
    return render(request, 'orders/staff_list.html', {
        'rows': rows, 'form': form, 'query': params.urlencode(),
        'page': page, 'has_next': more and page < MAX_PAGES, 'has_prev': page > 1,
        'at_page_cap': more and page >= MAX_PAGES,
        'first_row': (page - 1) * PER_PAGE + 1, 'last_row': (page - 1) * PER_PAGE + len(rows),
        'total': total, 'capped': capped, 'loaded_at': timezone.now(),
        'payment_choices': form.fields['payment'].choices,
    })


@role_required(ROLE_STAFF, ROLE_ADMIN)
def staff_detail_view(request, order_id):
    return _render_detail(request, _staff_order(order_id))


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_POST
def staff_mark_shipped_view(request, order_id):
    form = MarkShippedForm(request.POST)
    if not form.is_valid():
        return _render_detail(request, _staff_order(order_id), ship_form=form, status=400)
    try:
        mark_shipped(current_account(request), order_id,
                     form.cleaned_data['carrier'].pk, form.cleaned_data['tracking_number'])
    except Order.DoesNotExist:
        raise Http404
    except InvalidTransition as e:
        messages.error(request, str(e))
    else:
        messages.success(request, 'Order marked as shipped.')
    return redirect('orders:staff_detail', order_id=order_id)
