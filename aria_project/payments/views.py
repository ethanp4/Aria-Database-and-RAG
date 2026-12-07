"""Admin "Payment follow-ups": money states a person has to look at (no Stripe webhooks yet).

- Authorizations whose void failed (Payment VOID_FAILED): the hold may still be on the card.
  "Retry void" (payments/services.py) releases it when the gateway confirms; "Mark reconciled"
  (with a note) records that it was settled outside Aria and takes it off the list.
- Refund payouts the provider declined (Refund payout_declined): resolved on the refund page
  (admin: retry payout, or record a refund made outside Aria).
- Refund payouts with an unknown outcome (approved, payout attempted, a timeout or crash): retry
  "Issue refund" on the refund page with the same gateway key.
Card details are masked (last 4 only); risk data is not shown here.
"""
from datetime import timedelta

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from accounts.models import ROLE_ADMIN
from accounts.permissions import current_account, role_required
from payments import services
from payments.masking import mask_payment
from payments.models import Payment
from refunds.console import capped_count, customer_name
from refunds.models import Refund

ROWS = 50
# a payout younger than this may still be in flight
UNKNOWN_AFTER = timedelta(minutes=10)


@role_required(ROLE_ADMIN)
@require_GET
def followups_view(request):
    void_failed_qs = Payment.objects.filter(status=Payment.Status.VOID_FAILED, reconciled_at__isnull=True)
    declined_qs = Refund.objects.filter(status=Refund.Status.PAYOUT_DECLINED)
    unknown_qs = Refund.objects.filter(status=Refund.Status.APPROVED, payout_attempted_at__isnull=False,
                                       payout_attempted_at__lt=timezone.now() - UNKNOWN_AFTER)
    void_failed = list(void_failed_qs.select_related('order').order_by('-created_at', '-payment_id')[:ROWS])
    for p in void_failed:
        p.display = mask_payment(p)
    refunds = {
        'declined': list(declined_qs.select_related('order', 'account__profile').order_by('updated_at')[:ROWS]),
        'unknown': list(unknown_qs.select_related('order', 'account__profile').order_by('payout_attempted_at')[:ROWS]),
    }
    for rows in refunds.values():
        for r in rows:
            r.customer = customer_name(r)
    return render(request, 'payments/followups.html', {
        'void_failed': void_failed, 'void_failed_count': capped_count(void_failed_qs),
        'declined': refunds['declined'], 'declined_count': capped_count(declined_qs),
        'unknown': refunds['unknown'], 'unknown_count': capped_count(unknown_qs),
        'rows': ROWS, 'max_note': services.MAX_NOTE_LENGTH,
    })


@role_required(ROLE_ADMIN)
@require_POST
def retry_void_view(request, payment_id):
    payment = get_object_or_404(Payment.objects.select_related('order'), pk=payment_id)
    was = payment.status
    payment, released = services.retry_void(payment, current_account(request))
    if released:
        messages.success(request, f'Authorization on {payment.order.reference} released.')
    elif was != Payment.Status.VOID_FAILED:
        messages.info(request, f'Nothing to do: the payment on {payment.order.reference} is {payment.get_status_display().lower()}.')
    else:
        messages.error(request, f'The payment provider did not confirm the release for {payment.order.reference}. '
                                'Try again later or contact the provider.')
    return redirect('payments:followups')


@role_required(ROLE_ADMIN)
@require_POST
def reconcile_void_view(request, payment_id):
    payment = get_object_or_404(Payment.objects.select_related('order'), pk=payment_id)
    try:
        payment, changed = services.mark_reconciled(payment, current_account(request), request.POST.get('note'))
    except services.InvalidNote as exc:
        messages.error(request, f'{payment.order.reference}: {exc}')
        return redirect('payments:followups')
    if changed:
        messages.success(request, f'Hold on {payment.order.reference} marked reconciled.')
    else:
        messages.info(request, f'Nothing to do: the payment on {payment.order.reference} is not waiting for follow-up.')
    return redirect('payments:followups')
