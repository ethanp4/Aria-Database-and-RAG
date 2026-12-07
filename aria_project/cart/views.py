import logging
import uuid

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from accounts.permissions import current_account, customer_or_guest
from accounts.regions import normalize_region
from core.redirects import safe_next_url
from orders.emails import send_order_confirmation
from orders.links import guest_order_url
from orders.models import Order
from orders.pricing import SHIPPING_METHODS, UnsupportedTaxRegion, quote
from orders.services import InvalidCheckout, OutOfStock, PaymentDeclined, PaymentFailed, TotalChanged, place_order
from payments.test_cards import TEST_CARDS
from products.models import Product

from .cart import Cart
from .forms import AddToCartForm, CheckoutForm, ExpectedQuantityForm, UpdateCartForm

logger = logging.getLogger(__name__)


REMOVED_KEY = 'cart_removed'
UNAVAILABLE_KEY = 'checkout_unavailable'


def _warn_dropped(request, cart):
    for name in cart.dropped:
        messages.warning(request, f'{name} is no longer available and was removed from your cart.')


@customer_or_guest
def cart_detail_view(request):
    cart = Cart(request)
    lines = cart.lines()
    _warn_dropped(request, cart)
    # one-shot banners: "X removed from your cart" (with Undo) and D-10 "Item unavailable"
    removed = request.session.pop(REMOVED_KEY, None)
    unavailable = request.session.pop(UNAVAILABLE_KEY, None)
    return render(request, 'cart/detail.html', {
        'lines': lines,
        'subtotal': cart.subtotal(),
        'has_stock_problem': any(line.quantity > line.product.stock_quantity for line in lines),
        'removed': removed if isinstance(removed, dict) else None,
        'unavailable_ids': set(unavailable) if isinstance(unavailable, list) else set(),
    })


def _wants_json(request):
    # Ask Aria's approve / undo buttons (static/js/ask-aria.js) post the same form with
    # Accept: application/json and read the result instead of following a redirect
    return request.headers.get('Accept', '').startswith('application/json')


@customer_or_guest
@require_POST
def cart_add_view(request, product_id):
    product = get_object_or_404(Product, pk=product_id, is_active=True)
    form = AddToCartForm(request.POST)
    if form.is_valid():
        cart = Cart(request)
        previous = cart.quantity_of(product.pk)
        cart.add(product.pk, form.cleaned_data['quantity'])
        if _wants_json(request):
            return JsonResponse({'product_id': product.pk, 'name': product.name, 'previous': previous,
                                 'quantity': cart.quantity_of(product.pk), 'cart_count': cart.count()})
        messages.success(request, f'{product.name} was added to your cart.')
    else:
        if _wants_json(request):
            return JsonResponse({'error': 'Please enter a quantity between 1 and 99.'}, status=400)
        messages.error(request, 'Please enter a quantity between 1 and 99.')
    # the landing page's Add to cart returns to the landing page (same-site paths only)
    return redirect(safe_next_url(request, request.POST.get('next'),
                                  reverse('products:detail', args=[product.pk])))


@customer_or_guest
@require_POST
def cart_update_view(request, product_id):
    form = UpdateCartForm(request.POST)
    if _wants_json(request):
        # Ask Aria undo: set the quantity back; no flash message or "removed" banner. The page
        # sends the quantity it expects the line to have now (what its Add left); if the cart
        # changed since (another tab, the cart page), nothing is changed and it gets a 409.
        expected = ExpectedQuantityForm(request.POST)
        if not form.is_valid() or not expected.is_valid():
            return JsonResponse({'error': 'Please enter a quantity between 0 and 99.'}, status=400)
        qty = form.cleaned_data['quantity']
        if qty > 0:
            get_object_or_404(Product, pk=product_id, is_active=True)
        cart = Cart(request)
        current = cart.quantity_of(product_id)
        if current != expected.cleaned_data['expected']:
            return JsonResponse({'error': 'Your cart changed since then, so nothing was undone.',
                                 'product_id': product_id, 'quantity': current, 'cart_count': cart.count()},
                                status=409)
        cart.set(product_id, qty)
        return JsonResponse({'product_id': product_id, 'quantity': cart.quantity_of(product_id),
                             'cart_count': cart.count()})
    if form.is_valid():
        qty = form.cleaned_data['quantity']
        cart = Cart(request)
        # same gate as cart:add; removing (qty 0) stays allowed so dropped items can be cleared
        if qty > 0:
            product = get_object_or_404(Product, pk=product_id, is_active=True)
            cart.set(product_id, qty)
            if request.POST.get('undo'):
                messages.success(request, f'{product.name} is back in your cart.')
            else:
                messages.success(request, 'Your cart was updated.')
        else:
            previous = cart.quantity_of(product_id)
            cart.set(product_id, 0)
            product = Product.objects.filter(pk=product_id).only('name').first()
            if previous and product is not None:
                # D-04 item removed: the cart page shows "X removed" with an Undo button
                request.session[REMOVED_KEY] = {'id': product_id, 'name': product.name, 'qty': previous}
    else:
        if _wants_json(request):
            return JsonResponse({'error': 'Please enter a quantity between 0 and 99.'}, status=400)
        messages.error(request, 'Please enter a quantity between 0 and 99.')
    return redirect('cart:detail')


MSG_DECLINED = "Your payment didn't go through. You have not been charged."
# timeout / unknown gateway outcome: money may have moved, so don't promise "not charged"
MSG_PAYMENT_FAILED = ("We couldn't confirm your payment. If you see a charge, it will be "
                      "reversed — contact us if it isn't.")
MSG_PROCESSING = 'Your order is being processed. Refresh this page in a moment.'
MSG_TOTALS_CHANGED = 'Prices or totals changed. Please review and submit again.'
MSG_REVIEW_TOTAL = 'Please review your total and submit again.'
MSG_ITEM_DROPPED = 'Your cart changed because an item is no longer available. Please review your order.'
# no charge promise: the earlier order may have ended after a capture timeout, a failed void
# or a stock failure, and only the payment follow-ups (not this page) know what happened
MSG_STALE_CHECKOUT = ("Your earlier checkout didn't complete. "
                      'Please review your order and submit again.')
# a token whose order ended unpaid: the page was submitted again (back button after a decline)
STALE_STATUSES = (Order.Status.PAYMENT_FAILED, Order.Status.OUT_OF_STOCK)

# posted keys "Update totals" carries back into the re-rendered form
_GUEST_KEYS = ('contact_name', 'contact_email') + tuple(
    f'{prefix}-{name}' for prefix in ('ship', 'bill')
    for name in ('line1', 'line2', 'city', 'region', 'postal_code', 'country'))


def _parse_uuid(value):
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _shipping_method(values):
    method = values.get('shipping_method')
    return method if method in SHIPPING_METHODS else 'STANDARD'


# (country, region) to quote with, from submitted values that may not be valid yet.
# a customer's choice is looked up in their own address book only.
def _ship_location(form, values):
    if form.account is not None:
        own = form.fields['shipping_address'].queryset
        chosen = str(values.get('shipping_address') or '')
        address = (own.filter(pk=chosen).first() if chosen.isdigit() else None) or own.first()
        return (address.country, address.region) if address else None
    country = values.get('ship-country')
    try:
        return country, normalize_region(country, values.get('ship-region'))
    except ValidationError:
        return None


# returns (quote or None, bad_region); prices come from the db through the cart
def _quote_for(cart, form, values):
    location = _ship_location(form, values)
    if location is None:
        return None, False
    try:
        return quote(cart.subtotal(), _shipping_method(values), *location), False
    except UnsupportedTaxRegion:
        return None, True


def _initial_from_values(account, values):
    initial = {'billing_same': 'billing_same' in values}
    keys = ('shipping_address', 'billing_address') if account is not None else _GUEST_KEYS
    for key in keys:
        if key in values:
            initial[key] = values[key]
    if values.get('shipping_method') in SHIPPING_METHODS:
        initial['shipping_method'] = values['shipping_method']
    if values.get('test_card') in TEST_CARDS:
        initial['test_card'] = values['test_card']
    return initial


def _render_checkout(request, cart, form, q, *, error=None, bad_region=False, outcome=None,
                     status_url=None):
    return render(request, 'cart/checkout.html', {
        # 'declined' (D-09) or 'timeout' (D-11, payment status unknown); None otherwise
        'outcome': outcome,
        'status_url': status_url,
        'form': form,
        'lines': cart.lines(),
        'subtotal': cart.subtotal(),
        'quote': q,
        'error': error,
        'bad_region': bad_region,
        'is_guest': form.account is None,
        'no_shipping_address': (form.account is not None
                                and not form.fields['shipping_address'].queryset.exists()),
    })


# re-render a POST with a fresh quote; the hidden total is replaced so the next submit
# confirms the total the customer is now looking at
def _rerender(request, account, cart, *, error=None, fresh_token=False, outcome=None, status_url=None):
    data = request.POST.copy()
    if fresh_token or _parse_uuid(data.get('checkout_token')) is None:
        data['checkout_token'] = str(uuid.uuid4())
    form = CheckoutForm(account, data=data)
    q, bad_region = _quote_for(cart, form, data)
    data['expected_total'] = str(q.total) if q else ''
    form.is_valid()
    return _render_checkout(request, cart, form, q, error=error, bad_region=bad_region,
                            outcome=outcome, status_url=status_url)


def _order_url(account, order):
    if account is not None:
        return reverse('orders:detail', args=[order.pk])
    return guest_order_url(order)


# only the request that confirmed the order empties the cart and sends the email;
# a replayed old token (back button) must not wipe a cart built since
def _finish(request, account, cart, order):
    url = _order_url(account, order)
    if order.status == Order.Status.CONFIRMED:
        if getattr(order, 'was_created', False):
            cart.clear()
            send_order_confirmation(order, request.build_absolute_uri(url))
        messages.success(request, f'Order {order.reference} confirmed.')
    elif order.status == Order.Status.PENDING_PAYMENT:
        messages.info(request, MSG_PROCESSING)
    return redirect(url)


# GET shows a fresh checkout token; POST places at most one order per token.
# place_order manages its own transactions, so this view must not run inside one.
@customer_or_guest
@require_http_methods(['GET', 'POST'])
def checkout_view(request):
    account = current_account(request)
    if request.method == 'POST':
        return _checkout_post(request, account)
    cart = Cart(request)
    lines = cart.lines()
    _warn_dropped(request, cart)
    if not lines:
        return redirect('cart:detail')
    # query parameters are ignored: guest details and tokens never travel in a URL
    form = CheckoutForm(account)
    q, bad_region = _quote_for(cart, form, {})
    form.initial.update(checkout_token=uuid.uuid4(), expected_total=q.total if q else None)
    return _render_checkout(request, cart, form, q, bad_region=bad_region)


# "Update totals": re-quote the submitted selections and re-render, keeping the token.
# the form is unbound (posted values as initial) so half-filled fields show no errors.
# never places an order.
def _update_totals(request, account, cart):
    values = request.POST
    form = CheckoutForm(account, initial=_initial_from_values(account, values))
    q, bad_region = _quote_for(cart, form, values)
    form.initial.update(checkout_token=_parse_uuid(values.get('checkout_token')) or uuid.uuid4(),
                        expected_total=q.total if q else None)
    return _render_checkout(request, cart, form, q, bad_region=bad_region)


# the page of a checkout that already ended unpaid was submitted again: show a fresh checkout
# (new token, current total) to review. Nothing is placed or charged here, so submitting the
# stale page twice still creates nothing (invariant 4); only the fresh page can place an order.
def _stale_checkout(request, account, cart):
    _warn_dropped(request, cart)
    if not cart.lines():
        messages.info(request, 'Your cart is empty.')
        return redirect('cart:detail')
    return _rerender(request, account, cart, error=MSG_STALE_CHECKOUT, fresh_token=True)


def _checkout_post(request, account):
    cart = Cart(request)
    if request.POST.get('action') == 'update':
        if not cart.lines():
            return redirect('cart:detail')
        return _update_totals(request, account, cart)
    # a retried submit gets its order back even after the cart was cleared;
    # a token that belongs to someone else is "not found"
    token = _parse_uuid(request.POST.get('checkout_token'))
    existing = Order.objects.filter(checkout_token=token).first() if token else None
    if existing is not None:
        if existing.account_id != (account.pk if account else None):
            raise Http404
        if existing.status in STALE_STATUSES:
            return _stale_checkout(request, account, cart)
        return _finish(request, account, cart, existing)

    lines = cart.lines()
    # an item deactivated since the page was shown: say which one, not just "empty"
    _warn_dropped(request, cart)
    if not lines:
        messages.info(request, 'Your cart is empty.')
        return redirect('cart:detail')
    if cart.dropped:
        return _rerender(request, account, cart, error=MSG_ITEM_DROPPED)
    form = CheckoutForm(account, data=request.POST)
    if not form.is_valid():
        return _rerender(request, account, cart)

    # re-quote from current prices; the customer must have seen this exact total
    method = form.cleaned_data['shipping_method']
    shipping = form.shipping_data()
    try:
        q = quote(cart.subtotal(), method, shipping.country, shipping.region)
    except UnsupportedTaxRegion:
        return _rerender(request, account, cart)
    expected = form.cleaned_data['expected_total']
    if expected is None:
        return _rerender(request, account, cart, error=MSG_REVIEW_TOTAL)
    if expected != q.total:
        return _rerender(request, account, cart, error=MSG_TOTALS_CHANGED)

    card = form.selected_card()
    token = form.cleaned_data['checkout_token']
    try:
        order = place_order(
            account, lines, contact=form.contact(), shipping=shipping, billing=form.billing_data(),
            shipping_method=method, payment_token=card.token, last4=card.last4,
            method_type=card.method_type, card_brand=card.brand,
            checkout_token=form.cleaned_data['checkout_token'], expected_total=expected,
        )
    except TotalChanged:
        # a price or promotion changed between the check above and place_order's own pricing:
        # re-read the cart so the page shows the new prices and total
        return _rerender(request, account, Cart(request), error=MSG_TOTALS_CHANGED)
    except PaymentDeclined:
        return _rerender(request, account, cart, error=MSG_DECLINED, fresh_token=True, outcome='declined')
    except PaymentFailed:
        # the order row (PAYMENT_FAILED, never confirmed) is where the customer checks the status
        failed = Order.objects.filter(checkout_token=token).first()
        return _rerender(request, account, cart, error=MSG_PAYMENT_FAILED, fresh_token=True,
                         outcome='timeout', status_url=_order_url(account, failed) if failed else None)
    except OutOfStock as e:
        names = ', '.join(Product.objects.filter(pk__in=e.product_ids)
                          .order_by('name').values_list('name', flat=True))
        messages.error(request, f'Sorry, {names} sold out before your order completed. '
                                'You have not been charged.')
        request.session[UNAVAILABLE_KEY] = [int(pid) for pid in e.product_ids]
        return redirect('cart:detail')
    except InvalidCheckout as e:
        return _rerender(request, account, cart, error=str(e))
    except Order.DoesNotExist:
        raise Http404
    except Exception as exc:
        # gateway or database failure: place_order already left the order unconfirmed
        # (PAYMENT_FAILED + authorization voided). Friendly page instead of a raw 500.
        try:
            failed = Order.objects.filter(checkout_token=token).first()
        except Exception:
            failed = None
        # the order id, never the checkout token (it is the idempotency key for this checkout)
        logger.error('checkout failed unexpectedly: order=%s error=%s',
                     failed.pk if failed else None, type(exc).__name__)
        return render(request, 'cart/checkout_error.html', {
            'status_url': _order_url(account, failed) if failed else None,
        }, status=503)
    return _finish(request, account, cart, order)
