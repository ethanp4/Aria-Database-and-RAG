"""Admin follow-up on payments (payments/views.py). The checkout itself lives in orders/services.py."""
import logging

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from accounts.models import ROLE_ADMIN
from orders.models import Order, OrderEvent
from orders.services import void_authorization
from payments.gateway import get_gateway
from payments.models import Payment

logger = logging.getLogger(__name__)

MAX_NOTE_LENGTH = 500


class InvalidNote(ValueError):
    pass


def _require_admin(actor, message):
    if actor is None or actor.account_type != ROLE_ADMIN:
        raise PermissionDenied(message)


def retry_void(payment, actor, gateway=None):
    """Admin: try again to release an authorization whose void failed (Payment VOID_FAILED).

    VOIDED (+ OrderEvent void_retried) only when the gateway confirms; otherwise it stays
    VOID_FAILED. Idempotent: a payment that is no longer VOID_FAILED (or was reconciled) is
    returned unchanged and the gateway is not called. Returns (payment, released). Raises PermissionDenied (not admin).
    """
    _require_admin(actor, 'Only admins can release a held authorization.')
    gateway = gateway or get_gateway()
    with transaction.atomic():
        locked = Payment.objects.select_for_update().get(pk=payment.pk)
        if locked.status != Payment.Status.VOID_FAILED or locked.reconciled_at is not None:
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


def mark_reconciled(payment, actor, note):
    """Admin: record that a VOID_FAILED hold was settled outside Aria (checked with the gateway:
    it expired, was released there, or was captured and refunded), so it leaves the follow-ups list.

    Sets Payment.reconciled_at and writes an append-only OrderEvent void_reconciled with the note.
    The status stays VOID_FAILED and the gateway is not called. Idempotent: a payment that is not
    VOID_FAILED or is already reconciled is returned unchanged. Returns (payment, changed).
    Raises PermissionDenied (not admin), InvalidNote (blank or too long).
    """
    _require_admin(actor, 'Only admins can reconcile a held authorization.')
    note = (note or '').strip()
    if not note:
        raise InvalidNote('Please say how the hold was settled.')
    if len(note) > MAX_NOTE_LENGTH:
        raise InvalidNote(f'Please keep the note under {MAX_NOTE_LENGTH} characters.')
    with transaction.atomic():
        locked = Payment.objects.select_for_update().get(pk=payment.pk)
        if locked.status != Payment.Status.VOID_FAILED or locked.reconciled_at is not None:
            return locked, False
        locked.reconciled_at = timezone.now()
        locked.save(update_fields=['reconciled_at'])
        order = Order.objects.get(pk=locked.order_id)
        OrderEvent.objects.create(order=order, actor=actor, action=OrderEvent.Action.VOID_RECONCILED,
                                  from_status=order.status, to_status=order.status,
                                  note=f'Payment {locked.pk}: {note}')
    logger.info('void reconciled: payment=%s actor=%s', locked.pk, actor.pk)
    return locked, True
