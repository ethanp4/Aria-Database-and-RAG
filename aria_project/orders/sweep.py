"""Close orders stuck in PENDING_PAYMENT (a process crash or a lost request mid-checkout).

place_order normally leaves every order CONFIRMED, PAYMENT_FAILED or OUT_OF_STOCK. An order still
PENDING_PAYMENT long after checkout means the request died between writing the order and recording
the outcome; it may hold an authorization at the gateway. The scheduled job
`manage.py sweep_pending_payments --older-than 30m` (docs/deploy.md) runs sweep_pending_payments().

Rules:
- Only PENDING_PAYMENT orders are touched; the status is re-checked under the order row lock, so a
  CONFIRMED order (or one confirmed while the sweep runs) is never changed (invariant 1).
- Rows locked by a running checkout are skipped (skip_locked) and picked up by a later run.
- Every AUTHORIZED payment with a gateway ref is voided: VOIDED when the gateway confirms, else
  VOID_FAILED (admin follow-up; it may also mean the money was captured before the crash, so the
  follow-up needs reconciling with the gateway, not only a retried void: "Mark reconciled" on the
  Payment follow-ups page). An AUTHORIZED row without a ref can't be voided: FAILED.
- The void is called inside the transaction that holds the order and payment row locks (like the
  capture in place_order), so a slow gateway holds them for its timeout; a void that succeeded
  before a later failure in the same transaction is rolled back to AUTHORIZED and voided again on
  the next run (harmless: a void is idempotent).
- The order becomes PAYMENT_FAILED with an OrderEvent (payment_swept). Nothing was captured, so
  no stock was taken and nothing is restocked.
- Idempotent: a second run finds no PENDING_PAYMENT order and does nothing.
"""
import logging
from dataclasses import dataclass, field
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from orders.models import Order, OrderEvent
from orders.services import void_authorization
from payments.gateway import get_gateway
from payments.models import Payment

logger = logging.getLogger(__name__)

# anything shorter could close a checkout that is still talking to the gateway
MIN_AGE = timedelta(minutes=5)


@dataclass
class SweepResult:
    closed: list = field(default_factory=list)       # order ids marked PAYMENT_FAILED
    voided: int = 0                                  # authorizations released
    void_failed: int = 0                             # authorizations that could not be released
    skipped: int = 0                                 # locked by a running checkout, or no longer pending


def stuck_order_ids(older_than, now=None, limit=None):
    cutoff = (now or timezone.now()) - older_than
    qs = (Order.objects.filter(status=Order.Status.PENDING_PAYMENT, created_at__lt=cutoff)
          .order_by('created_at', 'order_id').values_list('pk', flat=True))
    return list(qs[:limit] if limit else qs)


def sweep_pending_payments(older_than, gateway=None, now=None, limit=None):
    if older_than < MIN_AGE:
        raise ValueError(f'older_than must be at least {MIN_AGE}.')
    gateway = gateway or get_gateway()
    result = SweepResult()
    for order_id in stuck_order_ids(older_than, now=now, limit=limit):
        outcome = sweep_order(order_id, gateway)
        if outcome is None:
            result.skipped += 1
            continue
        voided, failed = outcome
        result.closed.append(order_id)
        result.voided += voided
        result.void_failed += failed
    return result


# returns (voided, void_failed) counts, or None when the order was skipped
def sweep_order(order_id, gateway):
    with transaction.atomic():
        order = (Order.objects.select_for_update(skip_locked=True)
                 .filter(pk=order_id, status=Order.Status.PENDING_PAYMENT).first())
        if order is None:
            return None
        voided = failed = 0
        notes = []
        for payment in (Payment.objects.select_for_update()
                        .filter(order=order, status=Payment.Status.AUTHORIZED).order_by('pk')):
            if not payment.gateway_ref:
                payment.status = Payment.Status.FAILED
                notes.append(f'payment {payment.pk}: no authorization reference to release')
            elif void_authorization(gateway, order.pk, payment.gateway_ref):
                payment.status = Payment.Status.VOIDED
                voided += 1
                notes.append(f'payment {payment.pk}: authorization released')
            else:
                payment.status = Payment.Status.VOID_FAILED
                failed += 1
                notes.append(f'payment {payment.pk}: releasing the authorization failed')
            payment.save(update_fields=['status'])
        order.status = Order.Status.PAYMENT_FAILED
        order.confirmed_payment = None
        order.confirmed_at = None
        order.save(update_fields=['status', 'confirmed_payment', 'confirmed_at', 'updated_at'])
        note = 'Checkout did not finish; closed by the pending-payment sweep.'
        if notes:
            note += ' ' + '; '.join(notes) + '.'
        OrderEvent.objects.create(order=order, action=OrderEvent.Action.PAYMENT_SWEPT,
                                  from_status=Order.Status.PENDING_PAYMENT, to_status=order.status, note=note)
    logger.warning('pending order swept: order=%s voided=%s void_failed=%s', order_id, voided, failed)
    return voided, failed
