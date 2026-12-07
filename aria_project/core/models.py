from django.db import models
from django.db.models import Q


# a "Contact our dive staff" message from a customer (account) or a guest (email only).
# staff read and answer them in the console (Task 4). One submitted form -> at most one row
# (submission_key). The order link is only set when the order belongs to the sender.
class SupportMessage(models.Model):
    class Subject(models.TextChoices):
        ORDER = 'order', 'An order'
        SIZING = 'sizing', 'Sizing and fit'
        RETURNS = 'returns', 'Returns and refunds'
        SERVICING = 'servicing', 'Gear servicing'
        OTHER = 'other', 'Something else'

    class Status(models.TextChoices):
        NEW = 'new', 'New'
        IN_PROGRESS = 'in_progress', 'In progress'
        CLOSED = 'closed', 'Closed'

    message_id = models.BigAutoField(primary_key=True)
    # null for guests
    account = models.ForeignKey(
        'accounts.Account', on_delete=models.RESTRICT, null=True, blank=True, related_name='support_messages',
    )
    name = models.CharField(max_length=200)
    email = models.EmailField(max_length=254)
    # only linked when the order is the sender's own (customer: their account; guest: same email)
    order = models.ForeignKey(
        'orders.Order', on_delete=models.RESTRICT, null=True, blank=True, related_name='support_messages',
    )
    # the order number as typed, kept for staff even when it could not be linked
    order_reference = models.CharField(max_length=20, blank=True, default='')
    subject = models.CharField(max_length=20, choices=Subject.choices, default=Subject.OTHER)
    body = models.TextField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.NEW)
    # the last status change in the console (console:support_status): who and when
    status_changed_by = models.ForeignKey(
        'accounts.Account', on_delete=models.RESTRICT, null=True, blank=True, related_name='+',
    )
    status_changed_at = models.DateTimeField(null=True, blank=True)
    submission_key = models.UUIDField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'support_messages'
        indexes = [
            models.Index(fields=['status', '-created_at'], name='idx_support_status_created'),
            models.Index(fields=['account', '-created_at'], name='idx_support_account_created'),
            models.Index(fields=['created_at'], name='idx_support_created'),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(status__in=['new', 'in_progress', 'closed']),
                                   name='support_status_valid'),
            models.CheckConstraint(
                condition=Q(subject__in=['order', 'sizing', 'returns', 'servicing', 'other']),
                name='support_subject_valid',
            ),
            models.CheckConstraint(condition=~Q(body=''), name='support_body_not_empty'),
            models.CheckConstraint(condition=~Q(email=''), name='support_email_not_empty'),
        ]

    def __str__(self):
        return f'{self.reference} ({self.status})'

    # public reference shown to the sender, e.g. CS-000042
    @property
    def reference(self):
        return f'CS-{self.message_id:06d}' if self.message_id is not None else ''
