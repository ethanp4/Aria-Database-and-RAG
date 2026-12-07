"""Admin follow-up on payments (payments/views.py). The checkout itself lives in orders/services.py."""
import logging

from django.core.exceptions import PermissionDenied
from django.db import transaction

from accounts.models import ROLE_ADMIN
from orders.models import Order, OrderEvent
from orders.services import void_authorization
from payments.gateway import get_gateway
from payments.models import Payment

logger = logging.getLogger(__name__)


def retry_void(payment, actor, gateway=None):
    """Admin: try again to release an authorization whose void failed (Payment VOID_FAILED).

    VOIDED (+ OrderEvent void_retried) only when the gateway confirms; otherwise it stays
    VOID_FAILED. Idempotent: a payment that is no longer VOID_FAILED is returned unchanged and the
    gateway is not called. Returns (payment, released). Raises PermissionDenied (not admin).
    """
    if actor is None or actor.account_type != ROLE_ADMIN:
        raise PermissionDenied('Only admins can release a held authorization.')
    gateway = gateway or get_gateway()
    with transaction.atomic():
        locked = Payment.objects.select_for_update().get(pk=payment.pk)
        if locked.status != Payment.Status.VOID_FAILED:
            return locked, False
        released = bool(locked.gateway_ref) and void_authorization(gateway, locked.order_id, locked.gateway_ref)
        if released:
            locked.status = Payment.Status.VOIDED
            locked.save(update_fields=['status'])
            order = Order.objects.get(pk=locked.order_id)
            OrderEvent.objects.create(order=order, actor=actor, action=OrderEvent.Action.VOID_RETRIED,
                                      from_status=order.status, to_status=order.status,
                                      note=f'Payment {locked.pk}: authorization released on retry.')
    logger.info('void retried: payment=%s released=%s actor=%s', locked.pk, released, actor.pk)
    return locked, released
