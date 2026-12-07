"""Read-only refund facts for customer pages (order history, order detail, refund form).

Never returns risk data. Works with prefetched order.items / order.refunds(+items) so a list
of orders costs a fixed number of queries; request_refund in services.py re-checks all of
this under a row lock, so these helpers only decide what to SHOW.
"""
from refunds.models import Refund
from refunds.services import REFUNDABLE_ORDER_STATUSES, RETURN_WINDOW_DAYS, _days_since_delivery, customer_status

# prefetches a customer order list/detail needs: order.items(+product), order.refunds(+items)
ORDER_PREFETCH = ('items__product', 'refunds__items')


def _refunds(order):
    return sorted(order.refunds.all(), key=lambda r: (r.created_at, r.refund_id), reverse=True)


def latest_refund(order):
    refunds = _refunds(order)
    return refunds[0] if refunds else None


# {order_item_id: units still refundable} = ordered - units in requested/approved/refunded refunds
def refundable_quantities(order):
    taken = {}
    for refund in order.refunds.all():
        if refund.status in Refund.OPEN_OR_DONE:
            for item in refund.items.all():
                taken[item.order_item_id] = taken.get(item.order_item_id, 0) + item.quantity
    return {item.pk: item.quantity - taken.get(item.pk, 0) for item in order.items.all()}


def window_open(order):
    return _days_since_delivery(order) <= RETURN_WINDOW_DAYS


# (allowed, reason shown when not allowed)
def refund_eligibility(order):
    if order.status not in REFUNDABLE_ORDER_STATUSES or order.confirmed_payment_id is None:
        return False, "Refunds open once your order has shipped."
    if not window_open(order):
        return False, f'The {RETURN_WINDOW_DAYS}-day return window for this order has closed.'
    if not any(qty > 0 for qty in refundable_quantities(order).values()):
        return False, 'Every item on this order already has a refund request.'
    return True, ''


CUSTOMER_STATUS_LABELS = {
    Refund.Status.REQUESTED: 'Refund requested',
    Refund.Status.APPROVED: 'Refund approved',
    Refund.Status.REFUNDED: 'Refunded',
    Refund.Status.DECLINED: 'Refund declined',
    Refund.Status.CANCELLED: 'Refund cancelled',
}


# a declined payout is internal (an admin resolves it); the customer sees "Refund approved"
def status_label(status):
    return CUSTOMER_STATUS_LABELS.get(customer_status(status), 'Refund')
