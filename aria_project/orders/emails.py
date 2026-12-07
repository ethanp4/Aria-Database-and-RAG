import logging

from django.core.mail import send_mail
from django.template.loader import render_to_string

from accounts.verification import verified_email
from orders.pricing import SHIPPING_METHODS
from payments.masking import mask_payment

logger = logging.getLogger(__name__)


def recipient(order):
    """Where an order email may go: a guest's checkout address, or a signed-in customer's
    verified address only (accounts/verification.py; never an unconfirmed one)."""
    if order.account_id is None:
        return order.contact_email or None
    return verified_email(order.account_id)


# mail errors are logged (order id only) and never fail the checkout
def send_order_confirmation(order, order_url):
    to = recipient(order)
    if not to:
        return
    try:
        payment = order.confirmed_payment
        method = SHIPPING_METHODS.get(order.shipping_method)
        body = render_to_string('orders/email/confirmation.txt', {
            'order': order,
            'items': list(order.items.select_related('product')),
            'shipping_label': method.label if method else order.shipping_method,
            'payment_display': mask_payment(payment) if payment else '',
            'order_url': order_url,
        })
        send_mail(f'Your Aria order {order.reference}', body, None, [to])
    except Exception as exc:
        # no exc_info: SMTP errors can include the recipient address
        logger.error('Failed to send confirmation email for order %s (%s)', order.pk, type(exc).__name__)
