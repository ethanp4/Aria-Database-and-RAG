from urllib.parse import quote

from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from accounts.permissions import current_account, login_required
from core.ratelimit import hit as rate_limit_hit, is_limited
from orders.forms import OrderLookupForm
from orders.links import check_guest_order_key, guest_order_url
from orders.models import Order
from orders.pricing import SHIPPING_METHODS
from payments.masking import mask_payment
from refunds.customer import ORDER_PREFETCH, latest_refund, refund_eligibility, status_label
from refunds.services import customer_refund_view

LOOKUP_MISS = "We couldn't find an order with that number and email."
LOOKUP_LIMITED = 'Too many attempts. Please wait 15 minutes and try again, or contact us.'


# context for the shared order body; never includes risk_score
def _order_context(order):
    method = SHIPPING_METHODS.get(order.shipping_method)
    payment = order.confirmed_payment
    tracking_url = None
    template = order.carrier.tracking_url_template if order.carrier else None
    if template and order.tracking_number and template.startswith(('http://', 'https://')):
        tracking_url = template.replace('{tracking_number}', quote(order.tracking_number, safe=''))
    return {
        'order': order,
        'items': list(order.items.all() if _items_prefetched(order)
                      else order.items.select_related('product')),
        'shipping_label': method.label if method else order.shipping_method,
        'ship_lines': order.ship_address_lines(),
        'bill_lines': order.bill_address_lines(),
        'payment_display': mask_payment(payment) if payment else '',
        'tracking_url': tracking_url,
    }


def _items_prefetched(order):
    return 'items' in getattr(order, '_prefetched_objects_cache', {})


def _order_queryset():
    return Order.objects.select_related('carrier', 'confirmed_payment')


# one card per order: items, masked card (last 4 only), delivery and refund status.
# fixed query count per page: orders (+carrier, payment), items(+product), refunds(+items)
@login_required
def history_view(request):
    orders = (Order.objects.filter(account=current_account(request))
              .select_related('carrier', 'confirmed_payment')
              .prefetch_related(*ORDER_PREFETCH)
              .order_by('-created_at', '-order_id'))
    page_obj = Paginator(orders, 20).get_page(request.GET.get('page'))
    cards = []
    for order in page_obj:
        items = list(order.items.all())
        payment = order.confirmed_payment
        can_refund, _ = refund_eligibility(order)
        refund = latest_refund(order)
        cards.append({
            'order': order,
            'items': items,
            'payment_display': mask_payment(payment) if payment else '',
            'refund': refund,
            'refund_label': status_label(refund.status) if refund else '',
            'can_refund': can_refund,
        })
    return render(request, 'orders/history.html', {'page_obj': page_obj, 'cards': cards})


@login_required
def detail_view(request, order_id):
    order = get_object_or_404(_order_queryset().prefetch_related(*ORDER_PREFETCH),
                              pk=order_id, account=current_account(request))
    can_refund, refund_note = refund_eligibility(order)
    refunds = sorted(order.refunds.all(), key=lambda r: (r.created_at, r.refund_id), reverse=True)
    return render(request, 'orders/detail.html', {
        **_order_context(order),
        'can_refund': can_refund,
        'refund_note': refund_note,
        # customer-safe fields only (no risk data)
        'refunds': [{'pk': r.pk, 'badge_label': status_label(r.status), **customer_refund_view(r)}
                    for r in refunds],
    })


def guest_detail_view(request, order_id, key):
    order = get_object_or_404(_order_queryset(), pk=order_id, account__isnull=True)
    if not check_guest_order_key(order, key):
        raise Http404
    response = render(request, 'orders/detail.html', {**_order_context(order), 'is_guest': True})
    response['Referrer-Policy'] = 'no-referrer'
    # the URL is a bearer link to a guest's order: never keep the page in a shared cache or history cache
    response['Cache-Control'] = 'no-store'
    return response


# same response for every miss so the page does not reveal whether an order exists
# rate limited per IP and session (order numbers are sequential, so guessing must be slow)
def lookup_view(request):
    form = OrderLookupForm(request.POST or None)
    error = None
    if request.method == 'POST' and (is_limited(request, 'orders_lookup')
                                     or not rate_limit_hit(request, 'orders_lookup')):
        return render(request, 'orders/lookup.html', {'form': form, 'error': LOOKUP_LIMITED},
                      status=429)
    if request.method == 'POST' and form.is_valid():
        order = Order.objects.filter(
            pk=form.cleaned_data['order_number'], account__isnull=True,
            contact_email__iexact=form.cleaned_data['email'],
        ).first()
        if order:
            return redirect(guest_order_url(order))
        error = LOOKUP_MISS
    return render(request, 'orders/lookup.html', {'form': form, 'error': error})
