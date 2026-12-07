"""Refund domain (CLAUDE.md invariant 3: refunds are idempotent and duplicates are flagged).

Every write goes through refunds/services.py; never change status or amounts directly.
Risk fields (risk_score, risk_level, risk_factors) are staff/admin only: never render them
on customer pages or send them to the customer-facing chatbot (use CUSTOMER_FIELDS).
"""
from django.db import models
from django.db.models import F, Q


class Refund(models.Model):
    class Reason(models.TextChoices):
        DAMAGED = 'damaged', 'Arrived damaged'
        WRONG_SIZE = 'wrong_size', 'Wrong size'
        NOT_AS_DESCRIBED = 'not_as_described', 'Not as described'
        LATE_DELIVERY = 'late_delivery', 'Arrived late'
        CHANGED_MIND = 'changed_mind', 'Changed my mind'
        OTHER = 'other', 'Other'

    class Status(models.TextChoices):
        REQUESTED = 'requested', 'Requested'
        APPROVED = 'approved', 'Approved'
        DECLINED = 'declined', 'Declined'
        REFUNDED = 'refunded', 'Refunded'
        CANCELLED = 'cancelled', 'Cancelled'
        # the provider definitely refused the payout (nothing moved); an admin retries it with a
        # new attempt or records that it was refunded outside Aria (services.retry_payout /
        # mark_refunded_outside)
        PAYOUT_DECLINED = 'payout_declined', 'Payout declined'

    class RiskLevel(models.TextChoices):
        LOW = 'low', 'Low'
        MED = 'med', 'Medium'
        HIGH = 'high', 'High'

    # statuses whose items count against the refundable quantity
    OPEN_OR_DONE = (Status.REQUESTED, Status.APPROVED, Status.PAYOUT_DECLINED, Status.REFUNDED)

    refund_id = models.BigAutoField(primary_key=True)
    order = models.ForeignKey('orders.Order', on_delete=models.RESTRICT, related_name='refunds')
    # null only for guest orders; guests cannot request refunds in this release
    account = models.ForeignKey(
        'accounts.Account', on_delete=models.RESTRICT, null=True, blank=True, related_name='refunds',
    )
    payment = models.ForeignKey('payments.Payment', on_delete=models.RESTRICT, related_name='refunds')
    # server-computed from the order lines; never taken from the client
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    reason = models.CharField(max_length=20, choices=Reason.choices)
    customer_note = models.TextField(blank=True, default='')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.REQUESTED)
    decline_reason = models.TextField(blank=True, default='')

    # staff/admin only (see module docstring)
    risk_score = models.PositiveSmallIntegerField(default=0)
    risk_level = models.CharField(max_length=4, choices=RiskLevel.choices, default=RiskLevel.LOW)
    # [{"code": ..., "label": ..., "points": ...}], the "why" behind risk_score
    risk_factors = models.JSONField(default=list, blank=True)

    decided_by = models.ForeignKey(
        'accounts.Account', on_delete=models.RESTRICT, null=True, blank=True, related_name='+',
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    refunded_at = models.DateTimeField(null=True, blank=True)
    # committed before the gateway is called; once set the refund may already have been paid
    # out, so it can only be completed (retried with the same gateway key), never undone
    payout_attempted_at = models.DateTimeField(null=True, blank=True)
    gateway_ref = models.CharField(max_length=255, null=True, blank=True)
    # payout attempt number: the gateway key is refund-<idempotency_key> for attempt 1 and
    # refund-<idempotency_key>-a<n> after an admin retries a declined payout (services.payout_key)
    payout_attempt = models.PositiveSmallIntegerField(default=1, db_default=1)
    # an admin recorded that the money went back outside Aria (no gateway refund, no gateway_ref)
    refunded_outside = models.BooleanField(default=False, db_default=False)

    # optimistic concurrency: every transition increments it; callers pass the version they saw
    version = models.PositiveIntegerField(default=1)
    # one submitted refund form -> at most one refund row
    idempotency_key = models.UUIDField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'refunds'
        indexes = [
            models.Index(fields=['status', '-created_at'], name='idx_refunds_status_created'),
            models.Index(fields=['account', '-created_at'], name='idx_refunds_account_created'),
            models.Index(fields=['created_at'], name='idx_refunds_created'),
            # console Home: "decided today" and "refunded this quarter"
            models.Index(fields=['decided_at'], name='idx_refunds_decided'),
            models.Index(fields=['refunded_at'], name='idx_refunds_refunded'),
            # queue sorts (refunds/console.py SORTS): read the first page in index order instead of
            # joining every refund to its order and sorting (EXPLAIN: a seq scan of orders per page)
            models.Index(F('risk_score').desc(), 'created_at', 'refund_id', name='idx_refunds_risk_sort'),
            models.Index(F('amount').desc(), F('refund_id').desc(), name='idx_refunds_amount_sort'),
            # the open queue (status=requested) by risk: a small partial index
            models.Index(F('risk_score').desc(), 'created_at', 'refund_id', name='idx_refunds_open_risk',
                         condition=Q(status='requested')),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=['requested', 'approved', 'declined', 'refunded', 'cancelled',
                                        'payout_declined']),
                name='refund_status_valid',
            ),
            models.CheckConstraint(
                condition=Q(reason__in=['damaged', 'wrong_size', 'not_as_described', 'late_delivery',
                                        'changed_mind', 'other']),
                name='refund_reason_valid',
            ),
            models.CheckConstraint(condition=Q(risk_level__in=['low', 'med', 'high']),
                                   name='refund_risk_level_valid'),
            models.CheckConstraint(condition=Q(risk_score__gte=0) & Q(risk_score__lte=100),
                                   name='refund_risk_score_range'),
            models.CheckConstraint(condition=Q(amount__gt=0), name='refund_amount_positive'),
            models.CheckConstraint(condition=Q(version__gte=1), name='refund_version_positive'),
            models.CheckConstraint(condition=Q(payout_attempt__gte=1), name='refund_payout_attempt_positive'),
            models.CheckConstraint(condition=Q(refunded_outside=False) | Q(status='refunded'),
                                   name='refund_outside_is_refunded'),
            models.CheckConstraint(
                condition=~Q(status='declined') | ~Q(decline_reason=''),
                name='refund_declined_has_reason',
            ),
            models.CheckConstraint(
                condition=~Q(status__in=['approved', 'declined', 'refunded', 'payout_declined'])
                | (Q(decided_by__isnull=False) & Q(decided_at__isnull=False)),
                name='refund_decision_recorded',
            ),
            models.CheckConstraint(
                condition=~Q(status='refunded') | Q(refunded_at__isnull=False),
                name='refund_refunded_has_time',
            ),
        ]

    def __str__(self):
        return f'{self.reference} ({self.status})'

    # public reference, e.g. RF-000042
    @property
    def reference(self):
        return f'RF-{self.refund_id:06d}' if self.refund_id is not None else ''


class RefundItem(models.Model):
    refund_item_id = models.BigAutoField(primary_key=True)
    refund = models.ForeignKey(Refund, on_delete=models.CASCADE, related_name='items')
    order_item = models.ForeignKey('orders.OrderItem', on_delete=models.RESTRICT, related_name='refund_items')
    quantity = models.IntegerField()
    # this line's share of refund.amount: item price + tax_amount
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    # the item tax included in amount (never tax on shipping)
    tax_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    class Meta:
        db_table = 'refund_items'
        constraints = [
            models.UniqueConstraint(fields=['refund', 'order_item'], name='refund_item_unique_line'),
            models.CheckConstraint(condition=Q(quantity__gt=0), name='refund_item_quantity_positive'),
            models.CheckConstraint(condition=Q(amount__gte=0) & Q(tax_amount__gte=0),
                                   name='refund_item_amount_nonneg'),
        ]

    def __str__(self):
        return f'{self.quantity} x order item {self.order_item_id} on refund {self.refund_id}'


class AppendOnlyError(Exception):
    pass


# append-only audit trail: one row per status change (and per creation). The database rejects
# UPDATE and DELETE too (trigger, refunds migration 0005)
class RefundEvent(models.Model):
    class Action(models.TextChoices):
        REQUESTED = 'requested', 'Requested'
        APPROVED = 'approved', 'Approved'
        APPROVAL_UNDONE = 'approval_undone', 'Approval undone'
        DECLINED = 'declined', 'Declined'
        REFUNDED = 'refunded', 'Refunded'
        CANCELLED = 'cancelled', 'Cancelled'
        PAYOUT_DECLINED = 'payout_declined', 'Payout declined by the provider'
        PAYOUT_RETRIED = 'payout_retried', 'Payout retried'
        REFUNDED_OUTSIDE = 'refunded_outside', 'Refunded outside Aria'

    event_id = models.BigAutoField(primary_key=True)
    refund = models.ForeignKey(Refund, on_delete=models.RESTRICT, related_name='events')
    actor = models.ForeignKey(
        'accounts.Account', on_delete=models.RESTRICT, null=True, blank=True, related_name='+',
    )
    action = models.CharField(max_length=20, choices=Action.choices)
    from_status = models.CharField(max_length=20, blank=True, default='')
    to_status = models.CharField(max_length=20)
    note = models.TextField(blank=True, default='')
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'refund_events'
        indexes = [
            models.Index(fields=['refund', 'at'], name='idx_refund_events_refund_at'),
            models.Index(fields=['actor', '-at'], name='idx_refund_events_actor_at'),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(action__in=['requested', 'approved', 'approval_undone', 'declined',
                                        'refunded', 'cancelled', 'payout_declined', 'payout_retried',
                                        'refunded_outside']),
                name='refund_event_action_valid',
            ),
        ]

    def __str__(self):
        return f'{self.action} on refund {self.refund_id}'

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AppendOnlyError('Refund events cannot be changed.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyError('Refund events cannot be deleted.')


# a rejected refund attempt for items already under a requested/approved/refunded refund;
# kept for admin review (CLAUDE.md invariant 3)
class DuplicateRefundFlag(models.Model):
    class Reason(models.TextChoices):
        ITEMS_ALREADY_REFUNDED = 'items_already_refunded', 'Items already under a refund'

    flag_id = models.BigAutoField(primary_key=True)
    order = models.ForeignKey('orders.Order', on_delete=models.RESTRICT, related_name='duplicate_refund_flags')
    account = models.ForeignKey(
        'accounts.Account', on_delete=models.RESTRICT, null=True, blank=True,
        related_name='duplicate_refund_flags',
    )
    matched_refund = models.ForeignKey(
        Refund, on_delete=models.RESTRICT, null=True, blank=True, related_name='duplicate_flags',
    )
    # what was attempted: {"idempotency_key", "items": [[order_item_id, qty]], "reason"}
    attempt = models.JSONField()
    reason = models.CharField(max_length=40, choices=Reason.choices)
    reviewed = models.BooleanField(default=False)
    reviewed_by = models.ForeignKey(
        'accounts.Account', on_delete=models.RESTRICT, null=True, blank=True, related_name='+',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'duplicate_refund_flags'
        indexes = [
            models.Index(fields=['reviewed', '-created_at'], name='idx_dup_flags_reviewed'),
            models.Index(fields=['account', '-created_at'], name='idx_dup_flags_account'),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(reason__in=['items_already_refunded']),
                                   name='dup_flag_reason_valid'),
            models.CheckConstraint(
                condition=Q(reviewed=False) | (Q(reviewed_by__isnull=False) & Q(reviewed_at__isnull=False)),
                name='dup_flag_review_recorded',
            ),
        ]

    def __str__(self):
        return f'Duplicate refund flag {self.flag_id} (order {self.order_id})'


# fields a customer may see about their own refund (no risk, no staff identity)
CUSTOMER_FIELDS = ('reference', 'status', 'status_label', 'reason', 'reason_label', 'amount',
                   'customer_note', 'decline_reason', 'created_at', 'refunded_at')
