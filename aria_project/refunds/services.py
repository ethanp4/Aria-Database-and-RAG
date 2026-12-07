"""Refund workflow. The only code that writes refunds (CLAUDE.md invariant 3).

Lifecycle:
    request_refund (customer)  -> requested
    approve (staff/admin)      requested -> approved
    undo_approval (staff/admin) approved -> requested   (only before a payout was attempted)
    decline (staff/admin)      requested -> declined
    cancel (owning customer)   requested -> cancelled
    complete (staff/admin)     approved  -> refunded    (gateway refund + restock, once)
                               approved  -> payout_declined (the provider definitely said no)
    retry_payout (admin)       payout_declined -> approved -> complete with a new attempt key
    mark_refunded_outside (admin) payout_declined -> refunded (money returned outside Aria)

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
- Refundable orders: SHIPPED and DELIVERED only (ruling R7: an unshipped order would still
  ship refunded goods). Guest orders (no account) cannot request refunds in this release.
- Return window (ruling R6): RETURN_WINDOW_DAYS calendar days counted from Order.delivered_at,
  else Order.shipped_at (set by mark_shipped). Rows with neither (legacy/seed data) count
  from confirmed_at, else created_at, the strictest choice.
- Amount per line = unit price x quantity + its share of the ITEM tax. Tax on shipping and
  shipping itself are never refunded. Item tax = order tax x subtotal / (subtotal + shipping)
  when the region taxes shipping (orders/pricing.py), else the whole order tax. The tax refunded
  on an order never exceeds the item tax: the refund that covers the last refundable unit gets
  the exact remainder, so partial refunds sum to the full item total.
- Damaged / not-as-described items are written off on completion (ruling R5): no restock and
  no inventory movement; the RefundEvent note lists them. Other reasons restock.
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
from django.db.models import Q, Sum
from django.utils import timezone

from accounts.models import ROLE_ADMIN, ROLE_CUSTOMER, ROLE_STAFF
from orders.models import Order
from orders.pricing import UnsupportedTaxRegion, tax_rate_for
from payments.gateway import GatewayTimeout, get_gateway
from payments.models import Payment
from products.models import InventoryMovement, Product
from refunds.models import CUSTOMER_FIELDS, DuplicateRefundFlag, Refund, RefundEvent, RefundItem

logger = logging.getLogger(__name__)

CENT = Decimal('0.01')
MAX_NOTE_LENGTH = 1000
REFUNDABLE_ORDER_STATUSES = (Order.Status.SHIPPED, Order.Status.DELIVERED)
RETURN_WINDOW_DAYS = 30
NO_RESTOCK_REASONS = (Refund.Reason.DAMAGED, Refund.Reason.NOT_AS_DESCRIBED)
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


PAYOUT_DECLINED_MESSAGE = ('The payment provider declined this refund. Nothing was sent. '
                           'An admin can retry the payout or record a refund made outside Aria.')


class PayoutPending(InvalidTransition):
    def __init__(self):
        super().__init__('A payout has already been attempted for this refund. '
                         'It can only be completed (retry to confirm), not changed.')


# outcome unknown (timeout, unexpected error): money may have moved
class _GatewayFailed(Exception):
    pass


# the provider answered no: nothing moved
class _GatewayDeclined(Exception):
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


def _require_admin(actor):
    if actor is None or actor.account_type != ROLE_ADMIN:
        raise PermissionDenied('Only admins can resolve a declined payout.')


SECOND_PERSON_MESSAGE = ('You approved this refund, so a second person must issue it: '
                         'another staff member or an admin.')


def needs_second_person(refund, actor):
    """Separation of duties: whoever approved a refund may not also pay it out, unless an admin."""
    return (actor is not None and actor.account_type != ROLE_ADMIN
            and refund.decided_by_id is not None and refund.decided_by_id == actor.pk)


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


def _clean_note(note, required_message):
    note = (note or '').strip()
    if not note:
        raise InvalidRefund(required_message)
    if len(note) > MAX_NOTE_LENGTH:
        raise InvalidRefund(f'Please keep the note under {MAX_NOTE_LENGTH} characters.')
    return note


def payout_key(refund):
    """Gateway idempotency key of the refund's current payout attempt.

    Attempt 1 is refund-<idempotency_key> (unchanged from before attempts existed); an admin retry
    of a declined payout is refund-<idempotency_key>-a<n>. Every retry of one attempt (timeout,
    crash, double submit) reuses its key, so the provider never pays one attempt twice.
    """
    base = f'refund-{refund.idempotency_key}'
    return base if refund.payout_attempt <= 1 else f'{base}-a{refund.payout_attempt}'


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
        factors.append(_factor('order_age', f'Order age: {age_days} days since it was placed',
                               20 if age_days > 60 else 10))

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


# --- amounts and window ----------------------------------------------------------------------

def _calendar_days_since(moment, now=None):
    return (timezone.localdate(now or timezone.now()) - timezone.localdate(moment)).days


# return window start: delivered_at, else shipped_at; else confirmed/created (strictest)
def _days_since_delivery(order, now=None):
    start = order.delivered_at or order.shipped_at or order.confirmed_at or order.created_at
    return _calendar_days_since(start, now)


# the part of order.tax_amount charged on the items (not on shipping), per orders/pricing.py
def item_tax(order):
    try:
        taxes_shipping = tax_rate_for(order.ship_country, order.ship_region).taxes_shipping
    except UnsupportedTaxRegion:
        # region no longer in the table: assume shipping was taxed (the smaller refund)
        taxes_shipping = True
    base = order.subtotal + order.shipping_cost
    if taxes_shipping and order.shipping_cost and base:
        return _money(order.tax_amount * order.subtotal / base)
    return order.tax_amount


# (values, taxes) per order item. tax share = item tax x value / subtotal, but the tax on one
# order never exceeds item_tax: the refund that takes the last refundable unit gets the exact
# remainder (on its last line), so partial refunds add up to the full item total.
def _line_amounts(order, lines, wanted, taken):
    total_tax = item_tax(order)
    tax_committed = (RefundItem.objects
                     .filter(order_item__order=order, refund__status__in=Refund.OPEN_OR_DONE)
                     .aggregate(s=Sum('tax_amount'))['s'] or Decimal('0.00'))
    tax_left = max(total_tax - tax_committed, Decimal('0.00'))
    values, taxes = OrderedDict(), OrderedDict()
    for item_id, qty in wanted.items():
        values[item_id] = _money(lines[item_id].unit_price * qty)
        share = _money(total_tax * values[item_id] / order.subtotal) if order.subtotal else Decimal('0.00')
        taxes[item_id] = min(share, tax_left)
        tax_left -= taxes[item_id]
    takes_everything_left = all(
        taken.get(i, 0) + wanted.get(i, 0) >= line.quantity for i, line in lines.items()
    )
    if takes_everything_left:
        last = next(reversed(taxes))
        taxes[last] += tax_left
    return values, taxes


# --- customer --------------------------------------------------------------------------------

def request_refund(account, order, items, reason, note, idempotency_key):
    """Customer asks for a refund of some lines of their own paid order.

    items: {order_item_id: qty} or [(order_item_id, qty), ...]. The amount is computed here.
    Returns the Refund (refund.was_created is False when the key was already used for this
    order: a resubmitted form returns the original refund and creates nothing, even if the
    resubmitted items/reason/note differ from the first submission).

    Raises PermissionDenied (not a customer), Order.DoesNotExist (not their order, or a
    guest order), InvalidRefund (incl. not shipped yet / outside the return window),
    DuplicateRefund (items already under a refund, checked before the order status so a
    repeat on a fully refunded order is flagged too; a DuplicateRefundFlag has been
    committed for admin review).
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
        # one unreviewed flag per (order, matched refund): repeats are counted on it, so a customer
        # retrying can't fill the admin queue (the order lock above serialises this check)
        flag = (DuplicateRefundFlag.objects
                .filter(order=order, matched_refund=matched, reviewed=False).order_by('pk').first())
        if flag is not None:
            flag.attempt = {**flag.attempt, 'repeats': int(flag.attempt.get('repeats', 0)) + 1}
            flag.save(update_fields=['attempt'])
            return None, flag
        flag = DuplicateRefundFlag.objects.create(
            order=order, account=account, matched_refund=matched,
            reason=DuplicateRefundFlag.Reason.ITEMS_ALREADY_REFUNDED,
            attempt={'idempotency_key': str(key), 'items': [[i, q] for i, q in wanted.items()],
                     'reason': reason},
        )
        return None, flag

    if order.status not in REFUNDABLE_ORDER_STATUSES or order.confirmed_payment_id is None:
        raise InvalidRefund("This order can't be refunded yet. Refunds open once it has shipped.")
    if _days_since_delivery(order) > RETURN_WINDOW_DAYS:
        raise InvalidRefund(f'The {RETURN_WINDOW_DAYS}-day return window for this order has closed.')

    payment = Payment.objects.get(pk=order.confirmed_payment_id)
    values, taxes = _line_amounts(order, lines, wanted, taken)
    amounts = OrderedDict((i, values[i] + taxes[i]) for i in wanted)
    total = sum(amounts.values(), Decimal('0.00'))
    committed = (Refund.objects.filter(payment=payment, status__in=Refund.OPEN_OR_DONE)
                 .aggregate(s=Sum('amount'))['s'] or Decimal('0.00'))
    if total <= 0 or committed + total > payment.amount:
        # backstop; item value + item tax is always below the payment total
        raise InvalidRefund('There is nothing left to refund on this order.')

    score, level, factors = assess_risk(account, order, total)
    refund = Refund.objects.create(
        order=order, account=account, payment=payment, amount=total, reason=reason,
        customer_note=note, risk_score=score, risk_level=level, risk_factors=factors,
        idempotency_key=key,
    )
    RefundItem.objects.bulk_create([
        RefundItem(refund=refund, order_item_id=i, quantity=wanted[i], amount=amounts[i], tax_amount=taxes[i])
        for i in wanted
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
        if locked.payout_attempted_at is not None:
            raise PayoutPending()
        if locked.status != Refund.Status.REQUESTED:
            raise InvalidTransition('This refund has already been reviewed and can no longer be cancelled.')
        locked.status = Refund.Status.CANCELLED
        locked.version += 1
        locked.save(update_fields=['status', 'version', 'updated_at'])
        _event(locked, account, RefundEvent.Action.CANCELLED, Refund.Status.REQUESTED)
    return locked


def customer_status(status):
    return Refund.Status.APPROVED if status == Refund.Status.PAYOUT_DECLINED else status


def customer_refund_view(refund):
    """What a customer may see about their own refund: CUSTOMER_FIELDS only (no risk data,
    no staff identity). Use this for customer pages and the customer-facing chatbot.
    A declined payout is internal (an admin is resolving it): the customer sees it as approved."""
    status = customer_status(refund.status)
    values = {
        'reference': refund.reference,
        'status': status,
        'status_label': Refund.Status(status).label,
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
    if locked.payout_attempted_at is not None:
        raise PayoutPending()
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


def complete(refund, actor, gateway=None, *, _unsent_marker=None):
    """approved -> refunded: returns the money and restocks, exactly once.

    1. Short transaction: lock the refund, check it is approved and fits the payment, and
       commit payout_attempted_at. From then on undo_approval, decline and cancel raise
       PayoutPending: the money may have moved, so only retrying complete is allowed.
    2. Transaction: lock refund, payment and order; add to Payment.refunded_amount, mark
       refunded, mark the order REFUNDED if every unit is refunded; call gateway.refund;
       then restock (REFUND InventoryMovement) unless the reason is damaged/not as described
       (written off, listed in the RefundEvent note); write the RefundEvent. A gateway failure
       rolls step 2 back.
    The gateway key is derived from the refund and its payout attempt (payout_key), so a retry
    after a timeout or crash returns the provider's first answer and never refunds twice. Calling
    complete on a refunded refund returns it unchanged without touching the gateway.

    Separation of duties: the approver cannot issue their own approval (InvalidTransition)
    unless they are an admin.

    Raises PermissionDenied, InvalidTransition, RefundGatewayError. After a timeout the
    message says the refund may have been sent; retrying complete confirms it. After a
    definite gateway decline the refund moves to payout_declined and the payout marker is cleared
    (no money moved); only an admin resolves it (retry_payout / mark_refunded_outside).

    An InvalidTransition is always raised before the gateway call. If this call set the marker
    (or retry_payout set it for a new attempt, `_unsent_marker`), that attempt's key never reached
    the provider, so the marker is cleared again (_clear_unsent_marker): otherwise a refund whose
    payment filled up in between (overflow race) would stay "payout pending" with no way out.
    A marker from an earlier attempt that may have reached the gateway is always kept.
    """
    _require_decider(actor)
    gateway = gateway or get_gateway()
    unsent = _unsent_marker
    try:
        with transaction.atomic():
            r = Refund.objects.select_for_update().get(pk=refund.pk)
            if r.status == Refund.Status.REFUNDED:
                return r
            if r.status == Refund.Status.PAYOUT_DECLINED:
                raise InvalidTransition('The payment provider declined this payout. An admin can retry it '
                                        'or record a refund made outside Aria.')
            if r.status != Refund.Status.APPROVED:
                raise InvalidTransition('Only an approved refund can be paid out.')
            if needs_second_person(r, actor):
                raise InvalidTransition(SECOND_PERSON_MESSAGE)
            payment = Payment.objects.get(pk=r.payment_id)
            if payment.refunded_amount + r.amount > payment.amount:
                raise InvalidTransition('This refund is more than is left on the payment.')
            if r.payout_attempted_at is None:
                r.payout_attempted_at = timezone.now()
                r.save(update_fields=['payout_attempted_at', 'updated_at'])
                unsent = r.payout_attempted_at
        with transaction.atomic():
            r = _pay_out(refund.pk, actor, gateway)
    except InvalidTransition:
        if unsent is not None:
            _clear_unsent_marker(refund.pk, unsent)
        raise
    except _GatewayDeclined as exc:
        logger.error('refund gateway declined: refund=%s error=%s', refund.pk, exc)
        _mark_payout_declined(refund.pk, actor, str(exc))
        raise RefundGatewayError(PAYOUT_DECLINED_MESSAGE)
    except _GatewayFailed as exc:
        logger.error('refund gateway outcome unknown: refund=%s error=%s', refund.pk, exc)
        raise RefundGatewayError('The refund may have been sent; retry to confirm.')
    except RefundError:
        raise
    except Exception:
        # outcome unknown: the payout marker stays. no traceback: gateway exceptions may
        # carry request details
        logger.error('refund completion failed: refund=%s', refund.pk)
        raise
    logger.info('refund completed: refund=%s actor=%s', r.pk, actor.pk)
    return r


def _pay_out(refund_id, actor, gateway):
    r = Refund.objects.select_for_update().get(pk=refund_id)
    if r.status == Refund.Status.REFUNDED:  # a concurrent complete finished first
        return r
    if r.status != Refund.Status.APPROVED:
        raise InvalidTransition('Only an approved refund can be paid out.')
    payment = _lock_payment_for(r)
    _book_refund(r, payment)

    # a failure here rolls back every change in this transaction
    try:
        result = gateway.refund(payment, r.amount, payout_key(r))
    except GatewayTimeout:
        raise _GatewayFailed('timeout')
    except Exception as exc:
        raise _GatewayFailed(type(exc).__name__)
    if not result.ok:
        raise _GatewayDeclined(result.error)
    r.gateway_ref = result.ref
    r.save(update_fields=['status', 'refunded_at', 'version', 'gateway_ref', 'updated_at'])
    _restock_and_record(r, actor, RefundEvent.Action.REFUNDED, Refund.Status.APPROVED)
    return r


def _lock_payment_for(r):
    payment = Payment.objects.select_for_update().get(pk=r.payment_id)
    if payment.refunded_amount + r.amount > payment.amount:
        raise InvalidTransition('This refund is more than is left on the payment.')
    return payment


# the money side of a completed refund (not saved for r: the caller saves its own fields)
def _book_refund(r, payment):
    payment.refunded_amount += r.amount
    if payment.refunded_amount == payment.amount:
        payment.status = Payment.Status.REFUNDED
    payment.save(update_fields=['refunded_amount', 'status'])

    r.status = Refund.Status.REFUNDED
    r.refunded_at = timezone.now()
    r.version += 1
    _mark_order_if_fully_refunded(r)


# stock last: product rows stay locked only for the end of the transaction
def _restock_and_record(r, actor, action, from_status, note=''):
    by_product = {}
    names = []
    for item in r.items.select_related('order_item__product'):
        by_product.setdefault(item.order_item.product_id, 0)
        by_product[item.order_item.product_id] += item.quantity
        names.append(f'{item.quantity} x {item.order_item.product.name}')
    notes = [note] if note else []
    if r.reason in NO_RESTOCK_REASONS:
        notes.append('Written off, not restocked: ' + ', '.join(names))
    else:
        products = Product.objects.select_for_update().filter(pk__in=by_product).order_by('pk')
        for product in products:
            product.stock_quantity += by_product[product.pk]
            product.save(update_fields=['stock_quantity', 'updated_at'])
        InventoryMovement.objects.bulk_create([
            InventoryMovement(product_id=pid, change_qty=qty, reason=InventoryMovement.Reason.REFUND,
                              reference_order_id=r.order_id)
            for pid, qty in sorted(by_product.items())
        ])
    _event(r, actor, action, from_status, note=' · '.join(notes))


# an attempt whose key never reached the gateway (InvalidTransition before the call): clear its
# marker so the refund is a plain approved refund again (staff can undo and decline it, or an
# admin retries once the cause is fixed). Only the marker this attempt set, and only while still
# approved: a marker from an attempt that may have been sent is never cleared.
def _clear_unsent_marker(refund_id, marker):
    with transaction.atomic():
        r = Refund.objects.select_for_update().get(pk=refund_id)
        if r.status != Refund.Status.APPROVED or r.payout_attempted_at != marker:
            return
        r.payout_attempted_at = None
        r.save(update_fields=['payout_attempted_at', 'updated_at'])
    logger.warning('refund payout not sent, marker cleared: refund=%s attempt=%s', refund_id, r.payout_attempt)


# the provider definitely refused (nothing moved): approved -> payout_declined, marker cleared
def _mark_payout_declined(refund_id, actor, error):
    with transaction.atomic():
        r = Refund.objects.select_for_update().get(pk=refund_id)
        if r.status != Refund.Status.APPROVED:
            return r
        r.status = Refund.Status.PAYOUT_DECLINED
        r.payout_attempted_at = None
        r.version += 1
        r.save(update_fields=['status', 'payout_attempted_at', 'version', 'updated_at'])
        _event(r, actor, RefundEvent.Action.PAYOUT_DECLINED, Refund.Status.APPROVED,
               note=f'Attempt {r.payout_attempt}; provider answer: {(error or "declined")[:100]}')
    return r


def _lock_declined(refund, actor, expected_version):
    _require_admin(actor)
    expected_version = _parse_version(expected_version)
    r = Refund.objects.select_for_update().get(pk=refund.pk)
    if r.version != expected_version:
        raise StaleRefund(r)
    if r.status != Refund.Status.PAYOUT_DECLINED:
        raise InvalidTransition('Only a refund whose payout was declined can be resolved this way.')
    return r


def retry_payout(refund, actor, expected_version, gateway=None):
    """Admin: payout_declined -> approved with the next attempt number, then complete() with that
    attempt's gateway key (refund-<key>-a<n>). The attempt is committed before the gateway call,
    so a timeout is retried with complete() under the same key, and a double submit of the same
    page raises StaleRefund (expected_version). Raises PermissionDenied (not admin), StaleRefund,
    InvalidTransition, RefundGatewayError (as complete)."""
    with transaction.atomic():
        r = _lock_declined(refund, actor, expected_version)
        r.payout_attempt += 1
        r.status = Refund.Status.APPROVED
        # the payout marker is set in the same commit, so even if complete() stops before it
        # writes its own, this is never a plain approved refund staff could undo or treat as fresh
        r.payout_attempted_at = timezone.now()
        r.version += 1
        r.save(update_fields=['payout_attempt', 'status', 'payout_attempted_at', 'version', 'updated_at'])
        _event(r, actor, RefundEvent.Action.PAYOUT_RETRIED, Refund.Status.PAYOUT_DECLINED,
               note=f'Attempt {r.payout_attempt}')
    logger.info('refund payout retried: refund=%s attempt=%s actor=%s', r.pk, r.payout_attempt, actor.pk)
    # this attempt's key is new, so if complete() stops before the gateway call (InvalidTransition,
    # e.g. the payment filled up meanwhile) the marker is cleared instead of leaving it stuck
    return complete(r, actor, gateway=gateway, _unsent_marker=r.payout_attempted_at)


def mark_refunded_outside(refund, actor, note, expected_version):
    """Admin: payout_declined -> refunded without a gateway call, because the money went back
    another way (e.g. finance sent it). Books it like a completed refund (payment refunded amount,
    order REFUNDED when everything is refunded, restock or write-off) and keeps the admin's note in
    the RefundEvent. Raises PermissionDenied, InvalidRefund (no note), StaleRefund, InvalidTransition."""
    note = _clean_note(note, 'Please say how the money was returned.')
    with transaction.atomic():
        r = _lock_declined(refund, actor, expected_version)
        payment = _lock_payment_for(r)
        _book_refund(r, payment)
        r.refunded_outside = True
        r.save(update_fields=['status', 'refunded_at', 'version', 'refunded_outside', 'updated_at'])
        _restock_and_record(r, actor, RefundEvent.Action.REFUNDED_OUTSIDE, Refund.Status.PAYOUT_DECLINED,
                            note=note)
    logger.info('refund recorded as refunded outside Aria: refund=%s actor=%s', r.pk, actor.pk)
    return r


# order -> REFUNDED once every unit of every line is refunded (counting `refund`, which is
# being completed in this transaction and not saved yet)
def _mark_order_if_fully_refunded(refund):
    order = Order.objects.select_for_update().get(pk=refund.order_id)
    refunded = dict(
        RefundItem.objects.filter(order_item__order=order)
        .filter(Q(refund__status=Refund.Status.REFUNDED) | Q(refund=refund))
        .values('order_item').annotate(qty=Sum('quantity')).values_list('order_item', 'qty')
    )
    if all(refunded.get(oi_id, 0) >= qty for oi_id, qty in order.items.values_list('pk', 'quantity')):
        order.status = Order.Status.REFUNDED
        order.save(update_fields=['status', 'updated_at'])


# --- admin: duplicate refund flags -----------------------------------------------------------

def review_duplicate_flag(flag, actor):
    """Admin marks a duplicate-refund flag as reviewed. Idempotent: a flag that is already
    reviewed keeps its first reviewer. Raises PermissionDenied (not admin)."""
    if actor is None or actor.account_type != ROLE_ADMIN:
        raise PermissionDenied('Only admins can review duplicate refund flags.')
    with transaction.atomic():
        locked = DuplicateRefundFlag.objects.select_for_update().get(pk=flag.pk)
        if not locked.reviewed:
            locked.reviewed = True
            locked.reviewed_by = actor
            locked.reviewed_at = timezone.now()
            locked.save(update_fields=['reviewed', 'reviewed_by', 'reviewed_at'])
            logger.info('duplicate refund flag reviewed: flag=%s actor=%s', locked.pk, actor.pk)
    return locked
