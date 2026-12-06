"""Refund screens.

Customer (real, Figma 06 Prototype refund request steps): reason -> items -> confirm ->
requested, wired to refunds.services.request_refund. The draft (reason, note, items) lives
in the session between steps; the confirm form carries the whole request plus an idempotency
key generated per render (hidden fields), so a resubmitted confirm returns the refund it
already created and a second, different submission for the same items is rejected and
flagged by the service (invariant 3). Every
POST redirects (POST-redirect-GET). Customers never see risk data (customer_refund_view).

Staff (UI stubs until Task 4): the queue/review screens still show invented sample data,
GET only, and never write.
"""
import uuid

from django.contrib import messages
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from accounts.models import ROLE_ADMIN, ROLE_CUSTOMER, ROLE_STAFF
from accounts.permissions import current_account, role_required
from orders.models import Order
from payments.masking import mask_payment

from . import services
from .customer import ORDER_PREFETCH, refund_eligibility, refundable_quantities, status_label
from .models import Refund

STEPS = ('reason', 'items', 'confirm')
MSG_DUPLICATE = ('A refund has already been requested for these items. '
                 "We've passed this to our team to check, so there is nothing more you need to do.")
MSG_REQUESTED = 'Your refund request {ref} for {order} has been submitted. This is not a refund approval.'


def _draft_key(order):
    return f'refund_draft:{order.pk}'


def _draft(request, order):
    draft = request.session.get(_draft_key(order))
    return draft if isinstance(draft, dict) else {}


def _save_draft(request, order, **values):
    draft = {**_draft(request, order), **values}
    request.session[_draft_key(order)] = draft
    request.session.modified = True


def _clear_draft(request, order):
    request.session.pop(_draft_key(order), None)


def _step_url(order, step):
    return f"{reverse('refunds:request', args=[order.pk])}?step={step}"


def _parse_qty(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


# {order_item_id: qty} from the session draft, as ints (request_refund rejects anything else)
def _draft_items(draft):
    items = {}
    raw = draft.get('items')
    for key, qty in (raw.items() if isinstance(raw, dict) else ()):
        item_id, qty = _parse_qty(key), _parse_qty(qty)
        if item_id is not None and qty is not None and qty > 0:
            items[item_id] = qty
    return items


def _lines(order, draft_items):
    left = refundable_quantities(order)
    lines = []
    for item in order.items.all():
        chosen = draft_items.get(item.pk, 0)
        lines.append({
            'item': item, 'left': left.get(item.pk, 0), 'chosen': chosen,
            'qty_choices': range(1, left.get(item.pk, 0) + 1),
            'value': item.unit_price * chosen,
        })
    return lines


def _context(order, step, draft, **extra):
    lines = _lines(order, _draft_items(draft))
    chosen = [line for line in lines if line['chosen']]
    payment = order.confirmed_payment
    return {
        'order': order, 'step': step, 'steps': STEPS,
        'lines': lines, 'chosen': chosen,
        'items_value': sum((line['value'] for line in chosen), 0),
        'reasons': Refund.Reason.choices,
        'reason': draft.get('reason', ''),
        'reason_label': dict(Refund.Reason.choices).get(draft.get('reason', ''), ''),
        'note': draft.get('note', ''),
        'max_note': services.MAX_NOTE_LENGTH,
        # masked display only (brand + last 4); never the token
        'payment_display': mask_payment(payment) if payment else '',
        **extra,
    }


def _reason_post(request, order):
    reason = request.POST.get('reason', '')
    note = (request.POST.get('note') or '').strip()
    errors = {}
    if reason not in Refund.Reason.values:
        errors['reason'] = 'Please choose a reason.'
    if len(note) > services.MAX_NOTE_LENGTH:
        errors['note'] = f'Please keep this under {services.MAX_NOTE_LENGTH} characters.'
    if errors:
        draft = {**_draft(request, order), 'reason': reason, 'note': note}
        return render(request, 'refunds/request.html', _context(order, 'reason', draft, errors=errors))
    _save_draft(request, order, reason=reason, note=note)
    return redirect(_step_url(order, 'items'))


def _items_post(request, order):
    left = refundable_quantities(order)
    items, errors = {}, {}
    for item in order.items.all():
        if request.POST.get(f'item_{item.pk}') != 'on':
            continue
        qty = _parse_qty(request.POST.get(f'qty_{item.pk}', '1'))
        if qty is None or qty < 1 or qty > left.get(item.pk, 0):
            errors[item.pk] = f'Choose between 1 and {left.get(item.pk, 0)}.'
            continue
        items[str(item.pk)] = qty
    if errors or not items:
        draft = {**_draft(request, order), 'items': items}
        return render(request, 'refunds/request.html', _context(
            order, 'items', draft, item_errors=errors,
            errors={} if errors else {'items': 'Please choose at least one item.'}))
    _save_draft(request, order, items=items)
    return redirect(_step_url(order, 'confirm'))


# the confirm form carries the whole request (hidden fields), so every submitted form reaches
# request_refund: a second tab or a back-and-resubmit after success is flagged as a duplicate
def _posted_items(request):
    items = {}
    for value in request.POST.getlist('items'):
        item_id, _, qty = value.partition(':')
        item_id, qty = _parse_qty(item_id), _parse_qty(qty)
        if item_id is None or qty is None:
            return None
        items[item_id] = items.get(item_id, 0) + qty
    return items


def _confirm_post(request, account, order):
    key = request.POST.get('idempotency_key', '')
    # a resubmitted confirm (double click, back + resend): show the refund it already created
    try:
        replay = Refund.objects.filter(idempotency_key=uuid.UUID(key), account=account, order=order).first()
    except ValueError:
        replay = None
    if replay is not None:
        return redirect('refunds:detail', refund_id=replay.pk)

    items = _posted_items(request)
    draft = {'reason': request.POST.get('reason', ''), 'note': request.POST.get('note', ''),
             'items': {str(k): v for k, v in (items or {}).items()}}
    try:
        if not items:
            raise services.InvalidRefund('Please choose at least one item to return.')
        refund = services.request_refund(account, order, items, draft['reason'], draft['note'], key)
    except services.DuplicateRefund:
        # the attempt is already flagged for admin review by the service
        _clear_draft(request, order)
        messages.error(request, MSG_DUPLICATE)
        return redirect('orders:detail', order_id=order.pk)
    except services.InvalidRefund as e:
        return render(request, 'refunds/request.html', _context(
            order, 'confirm', draft, error=str(e), idempotency_key=uuid.uuid4()))
    except Order.DoesNotExist:
        raise Http404
    _clear_draft(request, order)
    if refund.was_created:
        messages.success(request, MSG_REQUESTED.format(ref=refund.reference, order=order.reference))
    return redirect('refunds:detail', refund_id=refund.pk)


# customer only: staff/admin 403; another customer's order (or a guest order) 404
@role_required(ROLE_CUSTOMER)
@require_http_methods(['GET', 'POST'])
def request_view(request, order_id):
    account = current_account(request)
    order = get_object_or_404(
        Order.objects.select_related('confirmed_payment').prefetch_related(*ORDER_PREFETCH),
        pk=order_id, account=account)
    step = request.GET.get('step', 'reason')
    if step not in STEPS:
        step = 'reason'

    if request.method == 'POST' and step == 'confirm':
        # always reaches request_refund so a duplicate attempt is flagged server side
        return _confirm_post(request, account, order)

    eligible, blocked = refund_eligibility(order)
    if not eligible:
        _clear_draft(request, order)
        return render(request, 'refunds/request.html', _context(order, 'blocked', {}, blocked=blocked))

    if request.method == 'POST':
        if step == 'reason':
            return _reason_post(request, order)
        return _items_post(request, order)

    draft = _draft(request, order)
    if step in ('items', 'confirm') and not draft.get('reason'):
        return redirect(_step_url(order, 'reason'))
    if step == 'confirm' and not _draft_items(draft):
        return redirect(_step_url(order, 'items'))
    # a new key per render of the confirm form: one rendered form -> at most one refund
    extra = {'idempotency_key': uuid.uuid4()} if step == 'confirm' else {}
    return render(request, 'refunds/request.html', _context(order, step, draft, **extra))


def _own_refund(request, refund_id):
    return get_object_or_404(
        Refund.objects.select_related('order', 'payment').prefetch_related('items__order_item__product'),
        pk=refund_id, account=current_account(request))


# the "Refund requested" screen and the customer's view of a refund afterwards
@role_required(ROLE_CUSTOMER)
@require_GET
def detail_view(request, refund_id):
    refund = _own_refund(request, refund_id)
    return render(request, 'refunds/detail.html', {
        'refund': services.customer_refund_view(refund),
        'refund_id': refund.pk,
        'badge_label': status_label(refund.status),
        'order': refund.order,
        'items': list(refund.items.all()),
        'payment_display': mask_payment(refund.payment),
        'can_cancel': refund.status == Refund.Status.REQUESTED and refund.payout_attempted_at is None,
    })


@role_required(ROLE_CUSTOMER)
@require_POST
def cancel_view(request, refund_id):
    account = current_account(request)
    refund = _own_refund(request, refund_id)
    if refund.status == Refund.Status.CANCELLED:
        messages.info(request, f'Refund request {refund.reference} was already cancelled.')
    else:
        try:
            services.cancel(refund, account)
            messages.success(request, f'Refund request {refund.reference} was cancelled.')
        except services.InvalidTransition as e:
            messages.error(request, str(e))
        except Refund.DoesNotExist:
            raise Http404
    return redirect('refunds:detail', refund_id=refund.pk)


# --- staff stubs (Task 4 replaces these) -----------------------------------------------------
# Everything below is invented placeholder data: no real order, customer or payment is read.
SAMPLE_REFUND = {
    'reference': 'RF-SAMPLE-1',
    'order_ref': 'AR-SAMPLE-1',
    'order_date': 'Sample order date',
    'customer': 'Sample customer',
    'customer_email': 'customer@example.com',
    'item_name': 'Sample open-heel fins',
    'item_detail': 'Sample size · Qty 1',
    'amount': '189.99',
    'payment_display': 'Visa •••• 4242',
    'reason': 'Size not suitable',
    'reason_text': 'Sample text: the item is unopened and the fit is wrong.',
    'submitted': 'Sample submission time',
    'decline_reason': 'Sample text: the item was opened and used, so it is not eligible under the returns policy.',
    'history': [
        {'order_ref': 'AR-SAMPLE-2', 'amount': '79.00', 'decision': 'Approved'},
        {'order_ref': 'AR-SAMPLE-3', 'amount': '99.00', 'decision': 'Declined'},
    ],
}

SAMPLE_QUEUE = [
    {'reference': 'RF-SAMPLE-1', 'order_ref': 'AR-SAMPLE-1', 'customer': 'Sample customer A',
     'amount': '189.99', 'reason': 'Size not suitable', 'risk': 'Low'},
    {'reference': 'RF-SAMPLE-2', 'order_ref': 'AR-SAMPLE-4', 'customer': 'Sample customer B',
     'amount': '89.95', 'reason': 'Arrived damaged', 'risk': 'Medium'},
    {'reference': 'RF-SAMPLE-3', 'order_ref': 'AR-SAMPLE-5', 'customer': 'Sample customer C',
     'amount': '249.00', 'reason': 'Duplicate request', 'risk': 'High'},
]

STAFF_STATES = ('review', 'processing', 'approved', 'decline-reason', 'declined')
STAFF_STATE_LABELS = {
    'review': 'Refund review',
    'processing': 'Processing refund',
    'approved': 'Refund approved',
    'decline-reason': 'Decline reason',
    'declined': 'Refund declined',
}


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_GET
def staff_queue_view(request):
    return render(request, 'refunds/staff_queue.html', {'requests': SAMPLE_QUEUE})


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_GET
def staff_review_view(request):
    state = request.GET.get('state', 'review')
    if state not in STAFF_STATES:
        state = 'review'
    return render(request, 'refunds/staff_review.html', {
        'state': state,
        'state_label': STAFF_STATE_LABELS[state],
        'states': STAFF_STATE_LABELS.items(),
        'refund': SAMPLE_REFUND,
    })
