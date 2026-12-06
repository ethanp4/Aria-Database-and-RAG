"""Refund workflow. The only code that writes refunds (CLAUDE.md invariant 3).

Lifecycle:
    request_refund (customer)  -> requested
    approve (staff/admin)      requested -> approved
    undo_approval (staff/admin) approved -> requested   (only before the money moves)
    decline (staff/admin)      requested -> declined
    cancel (owning customer)   requested -> cancelled
    complete (staff/admin)     approved  -> refunded    (gateway refund + restock, once)

Rules every caller can rely on:
- Every function runs in its own transaction.atomic() and locks the rows it changes with
  select_for_update(). Do not call them inside an outer transaction: request_refund must
  commit its DuplicateRefundFlag even though it then raises DuplicateRefund.
- Decisions take expected_version (the Refund.version the user saw). If another user changed
  the refund since, StaleRefund is raised and nothing changes ("Someone else changed it").
- Every transition writes one RefundEvent (append-only audit).
- Roles are checked here as well as in the views: a wrong role raises PermissionDenied (403);
  another customer's order/refund raises Order.DoesNotExist / Refund.DoesNotExist (show 404).
- RefundError messages are safe to show to the user.
- Risk data is staff/admin only; customer pages use customer_refund_view().

Decisions recorded for review:
- Refundable orders: CONFIRMED, SHIPPED, DELIVERED (payment captured). There is no customer
  cancel-before-shipping flow, so a CONFIRMED order is refunded like a shipped one.
  Guest orders (no account) cannot request refunds in this release.
- Amount per line = unit price x quantity + the line's proportional share of the order tax.
  Shipping is not refunded. The total is capped so refunds on one payment never exceed it.
- Refundable quantity per line = ordered - quantity in requested/approved/refunded refunds.
  Asking for more than that while another refund covers the line is a duplicate: rejected
  and flagged for admin review. Asking for more than was ordered with no overlap is invalid.
"""
import logging
import uuid
from collections import OrderedDict
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from accounts.models import ROLE_ADMIN, ROLE_CUSTOMER, ROLE_STAFF
from orders.models import Order
from payments.gateway import GatewayTimeout, get_gateway
from payments.models import Payment
from products.models import InventoryMovement, Product
from refunds.models import CUSTOMER_FIELDS, DuplicateRefundFlag, Refund, RefundEvent, RefundItem

logger = logging.getLogger(__name__)

CENT = Decimal('0.01')
MAX_NOTE_LENGTH = 1000
REFUNDABLE_ORDER_STATUSES = (Order.Status.CONFIRMED, Order.Status.SHIPPED, Order.Status.DELIVERED)
DECIDER_ROLES = (ROLE_STAFF, ROLE_ADMIN)


class RefundError(Exception):
    """Base class; the message is safe to show to the user."""


class InvalidRefund(RefundError):
    pass


class InvalidTransition(RefundError):
    pass


class DuplicateRefund(RefundError):
    def __init__(self, flag):
        super().__init__('A refund has already been requested for these items.')
        self.flag = flag
        self.matched_refund = flag.matched_refund


class StaleRefund(RefundError):
    def __init__(self, refund):
        super().__init__('Someone else changed this refund. Review the latest version and try again.')
        self.refund = refund
        self.current_version = refund.version


class RefundGatewayError(RefundError):
    pass


class _GatewayFailed(Exception):
    pass


# --- helpers ---------------------------------------------------------------------------------

def _money(value):
    return value.quantize(CENT, ROUND_HALF_UP)


def _require_customer(account):
    if account is None or account.account_type != ROLE_CUSTOMER:
        raise PermissionDenied('Only customers can do this.')


def _require_decider(actor):
    if actor is None or actor.account_type not in DECIDER_ROLES:
        raise PermissionDenied('Only staff and admins can decide refunds.')


def _parse_key(value):
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        raise InvalidRefund('This refund form has expired. Please start again.')


# items: mapping {order_item_id: qty} or iterable of (order_item_id, qty); repeats are summed
def _parse_items(items):
    pairs = items.items() if hasattr(items, 'items') else items
    wanted = OrderedDict()
    try:
        for item_id, qty in pairs:
            if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
                raise InvalidRefund('Please choose a quantity of at least 1 for each item.')
            item_id = int(item_id)
            wanted[item_id] = wanted.get(item_id, 0) + qty
    except (TypeError, ValueError):
        raise InvalidRefund('Please choose the items to refund.')
    if not wanted:
        raise InvalidRefund('Please choose the items to refund.')
    return wanted


def _parse_version(value):
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidRefund('This refund form has expired. Please reload and try again.')
    return value


def _event(refund, actor, action, from_status, note=''):
    RefundEvent.objects.create(refund=refund, actor=actor, action=action, from_status=from_status,
                               to_status=refund.status, note=note)


def _replayed(refund, account, order):
    # a key is only valid for the order and customer it was issued for
    if refund.account_id != account.pk or refund.order_id != order.pk:
        raise InvalidRefund('This refund form has already been used. Please start again.')
    refund.was_created = False
    return refund


# --- risk ------------------------------------------------------------------------------------

def _factor(code, label, points):
    return {'code': code, 'label': label, 'points': points}


def assess_risk(account, order, amount, now=None):
    """Transparent rule-based risk score (no ML). Staff/admin only.

    Returns (score 0-100, level 'low'|'med'|'high', factors). Each factor is
    {code, label, points}; the score is their sum, capped at 100.
    low < 30 <= med < 60 <= high.
    """
    now = now or timezone.now()
    year_ago = now - timedelta(days=365)
    factors = []

    prior = (Refund.objects.filter(account=account, created_at__gte=year_ago)
             .exclude(status=Refund.Status.CANCELLED).count())
    if prior:
        points = 10 if prior == 1 else 20 if prior == 2 else 35
        noun = 'request' if prior == 1 else 'requests'
        factors.append(_factor('prior_refunds', f'{prior} earlier refund {noun} in the last 12 months', points))

    age_days = (now - order.created_at).days
    if age_days > 30:
        factors.append(_factor('order_age', f'Order placed {age_days} days ago', 20 if age_days > 60 else 10))

    share = amount / order.total_amount if order.total_amount else Decimal('1')
    if share >= Decimal('0.5'):
        factors.append(_factor('amount_share', f'Refund is {share * 100:.0f}% of the order total',
                               20 if share >= Decimal('0.9') else 10))

    flags = DuplicateRefundFlag.objects.filter(account=account, created_at__gte=year_ago).count()
    if flags:
        noun = 'attempt' if flags == 1 else 'attempts'
        factors.append(_factor('duplicate_attempts', f'{flags} duplicate refund {noun} in the last 12 months',
                               25 if flags == 1 else 40))

    score = min(100, sum(f['points'] for f in factors))
    level = Refund.RiskLevel.HIGH if score >= 60 else Refund.RiskLevel.MED if score >= 30 else Refund.RiskLevel.LOW
    return score, level, factors


# --- customer --------------------------------------------------------------------------------

def request_refund(account, order, items, reason, note, idempotency_key):
    """Customer asks for a refund of some lines of their own paid order.

    items: {order_item_id: qty} or [(order_item_id, qty), ...]. The amount is computed here.
    Returns the Refund (refund.was_created is False when the key was already used for this
    order: a resubmitted form returns the original refund and creates nothing).

    Raises PermissionDenied (not a customer), Order.DoesNotExist (not their order, or a
    guest order), InvalidRefund, DuplicateRefund (items already under a refund; a
    DuplicateRefundFlag has been committed for admin review).
    """
    _require_customer(account)
    if order.account_id != account.pk:
        raise Order.DoesNotExist
    key = _parse_key(idempotency_key)
    wanted = _parse_items(items)
    if reason not in Refund.Reason.values:
        raise InvalidRefund('Please choose a reason for the refund.')
    note = (note or '').strip()
    if len(note) > MAX_NOTE_LENGTH:
        raise InvalidRefund(f'Please keep the note under {MAX_NOTE_LENGTH} characters.')

    existing = Refund.objects.filter(idempotency_key=key).first()
    if existing is not None:
        return _replayed(existing, account, order)

    try:
        with transaction.atomic():
            refund, flag = _request_locked(account, order.pk, wanted, reason, note, key)
    except IntegrityError:
        # the same key was inserted concurrently for another order
        existing = Refund.objects.filter(idempotency_key=key).first()
        if existing is None:
            raise
        return _replayed(existing, account, order)
    if flag is not None:
        logger.warning('duplicate refund attempt flagged: flag=%s order=%s account=%s',
                       flag.pk, order.pk, account.pk)
        raise DuplicateRefund(flag)
    logger.info('refund requested: refund=%s order=%s', refund.pk, order.pk)
    return refund


# returns (refund, None) or (None, flag)
def _request_locked(account, order_id, wanted, reason, note, key):
    # the order lock serialises every refund request for this order
    order = Order.objects.select_for_update().filter(pk=order_id, account=account).first()
    if order is None:
        raise Order.DoesNotExist
    existing = Refund.objects.filter(idempotency_key=key).first()
    if existing is not None:
        return _replayed(existing, account, order), None
    if order.status not in REFUNDABLE_ORDER_STATUSES or order.confirmed_payment_id is None:
        raise InvalidRefund("This order can't be refunded.")

    lines = {oi.pk: oi for oi in order.items.all()}
    if any(item_id not in lines for item_id in wanted):
        raise InvalidRefund('Some of the chosen items are not on this order.')

    taken = dict(
        RefundItem.objects.filter(order_item__order=order, refund__status__in=Refund.OPEN_OR_DONE)
        .values('order_item').annotate(qty=Sum('quantity')).values_list('order_item', 'qty')
    )
    over = [i for i, qty in wanted.items() if qty > lines[i].quantity - taken.get(i, 0)]
    if over:
        overlapping = [i for i in over if taken.get(i)]
        if not overlapping:
            raise InvalidRefund('You chose more items than were ordered.')
        matched = (Refund.objects.filter(order=order, status__in=Refund.OPEN_OR_DONE,
                                         items__order_item__in=overlapping)
                   .order_by('-created_at', '-refund_id').first())
        flag = DuplicateRefundFlag.objects.create(
            order=order, account=account, matched_refund=matched,
            reason=DuplicateRefundFlag.Reason.ITEMS_ALREADY_REFUNDED,
            attempt={'idempotency_key': str(key), 'items': [[i, q] for i, q in wanted.items()],
                     'reason': reason},
        )
        return None, flag

    payment = order.confirmed_payment
    amounts = OrderedDict()
    for item_id, qty in wanted.items():
        line = lines[item_id]
        value = _money(line.unit_price * qty)
        tax = _money(order.tax_amount * value / order.subtotal) if order.subtotal else Decimal('0.00')
        amounts[item_id] = value + tax
    total = sum(amounts.values(), Decimal('0.00'))
    committed = (Refund.objects.filter(payment=payment, status__in=Refund.OPEN_OR_DONE)
                 .aggregate(s=Sum('amount'))['s'] or Decimal('0.00'))
    remaining = payment.amount - committed
    if total > remaining:
        # rounding across partial refunds may exceed the payment by cents; trim the last line
        last = next(reversed(amounts))
        amounts[last] -= total - remaining
        total = remaining
    if total <= 0 or amounts[next(reversed(amounts))] < 0:
        raise InvalidRefund('There is nothing left to refund on this order.')

    score, level, factors = assess_risk(account, order, total)
    refund = Refund.objects.create(
        order=order, account=account, payment=payment, amount=total, reason=reason,
        customer_note=note, risk_score=score, risk_level=level, risk_factors=factors,
        idempotency_key=key,
    )
    RefundItem.objects.bulk_create([
        RefundItem(refund=refund, order_item_id=i, quantity=wanted[i], amount=amounts[i]) for i in wanted
    ])
    _event(refund, account, RefundEvent.Action.REQUESTED, '')
    refund.was_created = True
    return refund, None


def cancel(refund, account):
    """The owning customer withdraws a refund that is still requested.

    Raises PermissionDenied (not a customer), Refund.DoesNotExist (not theirs),
    InvalidTransition (already decided).
    """
    _require_customer(account)
    with transaction.atomic():
        locked = Refund.objects.select_for_update().filter(pk=refund.pk, account=account).first()
        if locked is None:
            raise Refund.DoesNotExist
        if locked.status != Refund.Status.REQUESTED:
            raise InvalidTransition('This refund has already been reviewed and can no longer be cancelled.')
        locked.status = Refund.Status.CANCELLED
        locked.version += 1
        locked.save(update_fields=['status', 'version', 'updated_at'])
        _event(locked, account, RefundEvent.Action.CANCELLED, Refund.Status.REQUESTED)
    return locked


def customer_refund_view(refund):
    """What a customer may see about their own refund: CUSTOMER_FIELDS only (no risk data,
    no staff identity). Use this for customer pages and the customer-facing chatbot."""
    values = {
        'reference': refund.reference,
        'status': refund.status,
        'status_label': refund.get_status_display(),
        'reason': refund.reason,
        'reason_label': refund.get_reason_display(),
        'amount': refund.amount,
        'customer_note': refund.customer_note,
        'decline_reason': refund.decline_reason,
        'created_at': refund.created_at,
        'refunded_at': refund.refunded_at,
    }
    return {k: values[k] for k in CUSTOMER_FIELDS}


# --- staff / admin ---------------------------------------------------------------------------

def _lock_for_decision(refund, actor, expected_version, allowed_from, message):
    _require_decider(actor)
    expected_version = _parse_version(expected_version)
    locked = Refund.objects.select_for_update().get(pk=refund.pk)
    if locked.version != expected_version:
        raise StaleRefund(locked)
    if locked.status not in allowed_from:
        raise InvalidTransition(message)
    return locked


def approve(refund, actor, expected_version):
    """requested -> approved. Raises PermissionDenied, StaleRefund, InvalidTransition."""
    with transaction.atomic():
        r = _lock_for_decision(refund, actor, expected_version, (Refund.Status.REQUESTED,),
                               'Only a requested refund can be approved.')
        r.status = Refund.Status.APPROVED
        r.decided_by = actor
        r.decided_at = timezone.now()
        r.version += 1
        r.save(update_fields=['status', 'decided_by', 'decided_at', 'version', 'updated_at'])
        _event(r, actor, RefundEvent.Action.APPROVED, Refund.Status.REQUESTED)
    logger.info('refund approved: refund=%s actor=%s', r.pk, actor.pk)
    return r


def undo_approval(refund, actor, expected_version):
    """approved -> requested, only while the money has not moved (not yet completed)."""
    with transaction.atomic():
        r = _lock_for_decision(refund, actor, expected_version, (Refund.Status.APPROVED,),
                               'Only an approved refund that has not been paid out can be undone.')
        r.status = Refund.Status.REQUESTED
        r.decided_by = None
        r.decided_at = None
        r.version += 1
        r.save(update_fields=['status', 'decided_by', 'decided_at', 'version', 'updated_at'])
        _event(r, actor, RefundEvent.Action.APPROVAL_UNDONE, Refund.Status.APPROVED)
    logger.info('refund approval undone: refund=%s actor=%s', r.pk, actor.pk)
    return r


def decline(refund, actor, reason, expected_version):
    """requested -> declined with a reason the customer will see."""
    reason = (reason or '').strip()
    if not reason:
        raise InvalidRefund('Please give a reason for declining.')
    if len(reason) > MAX_NOTE_LENGTH:
        raise InvalidRefund(f'Please keep the reason under {MAX_NOTE_LENGTH} characters.')
    with transaction.atomic():
        r = _lock_for_decision(refund, actor, expected_version, (Refund.Status.REQUESTED,),
                               'Only a requested refund can be declined.')
        r.status = Refund.Status.DECLINED
        r.decline_reason = reason
        r.decided_by = actor
        r.decided_at = timezone.now()
        r.version += 1
        r.save(update_fields=['status', 'decline_reason', 'decided_by', 'decided_at', 'version',
                              'updated_at'])
        _event(r, actor, RefundEvent.Action.DECLINED, Refund.Status.REQUESTED, note=reason)
    logger.info('refund declined: refund=%s actor=%s', r.pk, actor.pk)
    return r


def complete(refund, actor, gateway=None):
    """approved -> refunded: returns the money and restocks, exactly once.

    In one transaction: lock the refund, payment and products; restock with REFUND
    InventoryMovements; add to Payment.refunded_amount; mark refunded; then call
    gateway.refund last, so any db error rolls back before money moves and a gateway
    failure rolls everything back. The gateway key is derived from the refund, so a retry
    after a timeout or crash can never refund twice. Calling complete on a refunded refund
    returns it unchanged without touching the gateway.

    Raises PermissionDenied, InvalidTransition, RefundGatewayError (nothing changed; safe to retry).
    """
    _require_decider(actor)
    gateway = gateway or get_gateway()
    try:
        with transaction.atomic():
            r = Refund.objects.select_for_update().get(pk=refund.pk)
            if r.status == Refund.Status.REFUNDED:
                return r
            if r.status != Refund.Status.APPROVED:
                raise InvalidTransition('Only an approved refund can be paid out.')
            payment = Payment.objects.select_for_update().get(pk=r.payment_id)
            if payment.refunded_amount + r.amount > payment.amount:
                raise InvalidTransition('This refund is more than is left on the payment.')

            items = list(r.items.select_related('order_item'))
            by_product = {}
            for item in items:
                pid = item.order_item.product_id
                by_product[pid] = by_product.get(pid, 0) + item.quantity
            products = Product.objects.select_for_update().filter(pk__in=by_product).order_by('pk')
            for product in products:
                product.stock_quantity += by_product[product.pk]
                product.save(update_fields=['stock_quantity', 'updated_at'])
            InventoryMovement.objects.bulk_create([
                InventoryMovement(product_id=pid, change_qty=qty, reason=InventoryMovement.Reason.REFUND,
                                  reference_order_id=r.order_id)
                for pid, qty in sorted(by_product.items())
            ])

            payment.refunded_amount += r.amount
            if payment.refunded_amount == payment.amount:
                payment.status = Payment.Status.REFUNDED
            payment.save(update_fields=['refunded_amount', 'status'])

            r.status = Refund.Status.REFUNDED
            r.refunded_at = timezone.now()
            r.version += 1
            r.save(update_fields=['status', 'refunded_at', 'version', 'updated_at'])
            _event(r, actor, RefundEvent.Action.REFUNDED, Refund.Status.APPROVED)
            _mark_order_if_fully_refunded(r.order_id)

            # money moves last; a failure here rolls back every change above
            try:
                result = gateway.refund(payment, r.amount, f'refund-{r.idempotency_key}')
            except GatewayTimeout:
                raise _GatewayFailed('timeout')
            if not result.ok:
                raise _GatewayFailed(result.error)
            r.gateway_ref = result.ref
            r.save(update_fields=['gateway_ref'])
    except _GatewayFailed as exc:
        logger.error('refund gateway failed: refund=%s error=%s', refund.pk, exc)
        raise RefundGatewayError('The refund could not be sent to the payment provider. Nothing was '
                                 'changed; please try again.')
    except RefundError:
        raise
    except Exception:
        # no traceback: gateway exceptions may carry request details
        logger.error('refund completion failed: refund=%s', refund.pk)
        raise
    logger.info('refund completed: refund=%s actor=%s', r.pk, actor.pk)
    return r


# order -> REFUNDED once every unit of every line has been refunded
def _mark_order_if_fully_refunded(order_id):
    order = Order.objects.select_for_update().get(pk=order_id)
    refunded = dict(
        RefundItem.objects.filter(order_item__order=order, refund__status=Refund.Status.REFUNDED)
        .values('order_item').annotate(qty=Sum('quantity')).values_list('order_item', 'qty')
    )
    if all(refunded.get(oi_id, 0) >= qty for oi_id, qty in order.items.values_list('pk', 'quantity')):
        order.status = Order.Status.REFUNDED
        order.save(update_fields=['status', 'updated_at'])
