"""Staff/admin refund console (Figma Data Screen: refund queue, refund detail, bulk tools,
AI assist, duplicate flags).

Every decision goes through refunds/services.py with the version the user saw
(expected_version), so a stale page raises StaleRefund ("Someone else changed it").

Confirmation (user requirement): approve, undo approval, issue refund, decline and the
bulk actions only act when the POST carries confirm=1. That field is only sent by the
confirm button inside the <dialog> (JS) or on the server-rendered confirm page (no JS).
A POST without it renders the confirm page and changes nothing.
"""
import logging
from datetime import datetime

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError
from django.db.models import Count, Sum
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from accounts.models import ROLE_ADMIN, ROLE_STAFF
from accounts.permissions import current_account, role_required
from core.redirects import safe_next_url
from orders.models import Order
from payments.masking import mask_payment

from . import assist, services
from .console import (
    MAX_PAGES, PER_PAGE, SORT_LABELS, QueueFilters, capped_count, customer_email, customer_name,
    first_item_label, page_of, queue_queryset, quarter_start, reason_breakdown,
)
from .models import DuplicateRefundFlag, Refund, RefundEvent

logger = logging.getLogger(__name__)

MAX_BULK = 50
BULK_UNDO_KEY = 'refund_bulk_undo'
BULK_UNDO_MINUTES = 10
ACTIONS = {
    'approve': {'title': 'Approve refund', 'button': 'Yes, approve refund',
                'text': 'The money is not sent yet. You can undo the approval until someone issues the refund.'},
    'undo': {'title': 'Undo approval', 'button': 'Yes, undo approval',
             'text': 'The refund goes back to "Requested" and waits for a new decision.'},
    'decline': {'title': 'Decline refund', 'button': 'Yes, decline refund',
                'text': 'The customer sees the reason you give. This cannot be undone.'},
    'complete': {'title': 'Issue refund', 'button': 'Yes, issue refund',
                 'text': "This returns the money to the customer's original payment method. It cannot be undone."},
    # admin only: resolving a payout the provider declined
    'retry': {'title': 'Retry payout', 'button': 'Yes, retry payout',
              'text': 'This sends the refund to the payment provider again as a new attempt. '
                      'If the provider declines again, nothing is sent.'},
    'outside': {'title': 'Record refund made outside Aria', 'button': 'Yes, mark as refunded',
                'text': 'Use this only when the money has already gone back another way. Aria sends '
                        'nothing; the refund is marked refunded and the items are restocked or written off.'},
}


ACTION_URLS = {'approve': 'staff_approve', 'undo': 'staff_undo', 'decline': 'staff_decline',
               'complete': 'staff_complete', 'retry': 'staff_retry_payout', 'outside': 'staff_refunded_outside'}


def _version(raw):
    try:
        return int(raw)
    except (TypeError, ValueError):
        return raw  # services._parse_version rejects it with a safe message


def _detail_queryset():
    return Refund.objects.select_related('order', 'account__profile', 'payment', 'decided_by')


def _confirmed(request):
    return request.POST.get('confirm') == '1'


def _query_without(params, *names):
    params = params.copy()
    for name in names:
        params.pop(name, None)
    return params.urlencode()


# --- queue -----------------------------------------------------------------------------------

def _bulk_undo_state(request):
    state = request.session.get(BULK_UNDO_KEY)
    if not isinstance(state, dict):
        return None
    try:
        at = datetime.fromisoformat(state['at'])
        versions = {int(k): int(v) for k, v in state['versions'].items()}
    except (KeyError, TypeError, ValueError, AttributeError):
        request.session.pop(BULK_UNDO_KEY, None)
        return None
    left = BULK_UNDO_MINUTES * 60 - (timezone.now() - at).total_seconds()
    if left <= 0 or state.get('actor') != request.session.get('account_id'):
        request.session.pop(BULK_UNDO_KEY, None)
        return None
    return {'versions': versions, 'minutes_left': max(1, int(left // 60) + (1 if left % 60 else 0)),
            'amount': state.get('amount', ''), 'count': len(versions)}


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_GET
def queue_view(request):
    filters = QueueFilters.from_query(request.GET)
    now = timezone.now()
    try:
        qs = queue_queryset(filters).prefetch_related('items__order_item__product')
        rows, more = page_of(qs, filters.page)
        total, capped = capped_count(queue_queryset(filters))
        q_start, q_number, q_year = quarter_start(now)
        reasons = reason_breakdown(q_start)
    except DatabaseError:
        logger.exception('refund queue query failed')
        return render(request, 'refunds/staff_queue.html', {'load_error': True, 'filters': filters},
                      status=503)

    # "out of date": rows changed after the time the user last loaded the page (?since=)
    since = None
    raw_since = request.GET.get('since')
    if raw_since:
        try:
            since = datetime.fromisoformat(raw_since)
            if timezone.is_naive(since):
                since = None
        except ValueError:
            since = None

    selected = set()
    for value in request.GET.get('select', '').split(','):
        if value.strip().isdigit():
            selected.add(int(value))

    viewer = current_account(request)
    for r in rows:
        r.needs_second_person = r.status == Refund.Status.APPROVED and services.needs_second_person(r, viewer)
        r.customer = customer_name(r)
        r.product_label = first_item_label(r)
        r.changed = since is not None and r.updated_at > since
        r.selected = r.pk in selected and r.status == Refund.Status.REQUESTED

    assist_on = assist.is_on(request)
    params = request.GET.copy()
    return render(request, 'refunds/staff_queue.html', {
        'filters': filters,
        'rows': rows,
        'total': total,
        'capped': capped,
        'has_next': more and filters.page < MAX_PAGES,
        'has_prev': filters.page > 1,
        # past the last page we serve: ask for narrower filters instead of a deep OFFSET
        'at_page_cap': more and filters.page >= MAX_PAGES,
        'first_row': (filters.page - 1) * PER_PAGE + 1,
        'last_row': (filters.page - 1) * PER_PAGE + len(rows),
        'page_query': _query_without(params, 'page', 'since', 'select'),
        'filter_query': _query_without(params, 'page', 'since', 'select', 'sort'),
        'refresh_query': _query_without(params, 'since', 'select'),
        'loaded_at': now,
        'changed_count': sum(1 for r in rows if r.changed),
        'statuses': Refund.Status.choices,
        'reasons_choices': Refund.Reason.choices,
        'risks': Refund.RiskLevel.choices,
        'sorts': SORT_LABELS.items(),
        'reasons': reasons,
        'quarter_label': f'Q{q_number} {q_year}',
        'assist_on': assist_on,
        'suggestion': assist.suggest_for_queue(rows) if assist_on else None,
        'bulk_undo': _bulk_undo_state(request),
        'max_bulk': MAX_BULK,
    })


# --- detail ----------------------------------------------------------------------------------

def _history(refund):
    """Bounded customer history: totals plus the 5 latest orders and refund counts."""
    if refund.account_id is None:
        return None
    orders = Order.objects.filter(account_id=refund.account_id)
    agg = orders.aggregate(n=Count('pk'), total=Sum('total_amount'))
    by_status = dict(Refund.objects.filter(account_id=refund.account_id).exclude(pk=refund.pk)
                     .values_list('status').annotate(n=Count('pk')).values_list('status', 'n'))
    recent = list(orders.order_by('-created_at', '-order_id')[:5])
    return {
        'orders': agg['n'], 'total': agg['total'] or 0, 'recent': recent,
        'refunds': sum(by_status.values()),
        # staff approved a payout_declined refund too; only the provider refused the payout
        'approved': sum(by_status.get(s, 0) for s in (Refund.Status.APPROVED, Refund.Status.PAYOUT_DECLINED,
                                                      Refund.Status.REFUNDED)),
        'declined': by_status.get(Refund.Status.DECLINED, 0),
        'since': refund.account.created_at,
    }


def _toast(refund, done):
    if done == 'approved' and refund.status == Refund.Status.APPROVED:
        return {'text': f'Approved {refund.reference}. Nothing is paid until someone issues the refund.',
                'undo': refund.payout_attempted_at is None}
    if done == 'undone' and refund.status == Refund.Status.REQUESTED:
        return {'text': f'Approval undone. {refund.reference} is waiting for a decision again.'}
    if done == 'declined' and refund.status == Refund.Status.DECLINED:
        return {'text': f'Declined {refund.reference}. The customer will see your reason.'}
    if done == 'refunded' and refund.status == Refund.Status.REFUNDED:
        return {'text': f'Refund {refund.reference} issued to the original payment method.'}
    if done == 'refunded_outside' and refund.refunded_outside:
        return {'text': f'{refund.reference} recorded as refunded outside Aria.'}
    return None


def _detail_context(request, refund):
    events = list(RefundEvent.objects.filter(refund=refund).select_related('actor').order_by('at', 'event_id'))
    history = _history(refund)
    suggestion = None
    assist_on = assist.is_on(request)
    if assist_on:
        suggestion = assist.suggest(refund, declined_before=history['declined'] if history else 0)
    no_payout = refund.payout_attempted_at is None
    viewer = current_account(request)
    resolvable = (refund.status == Refund.Status.PAYOUT_DECLINED
                  and viewer is not None and viewer.account_type == ROLE_ADMIN)
    second_person = (refund.status == Refund.Status.APPROVED
                     and services.needs_second_person(refund, current_account(request)))
    changed = None
    if request.GET.get('changed') and events:
        last = events[-1]
        changed = {'event': last, 'who': last.actor.username if last.actor else 'the customer'}
    return {
        'refund': refund,
        'order': refund.order,
        'customer': customer_name(refund),
        # the confirm dialogs say what is being decided, like the no-JS confirm page
        'dialog_summary': f'{customer_name(refund)} · CAD {refund.amount:,.2f} · {refund.get_reason_display()}',
        'email': customer_email(refund),
        'items': list(refund.items.select_related('order_item__product')),
        'events': events,
        'history': history,
        'payment_display': mask_payment(refund.payment),
        'assist_on': assist_on,
        'suggestion': suggestion,
        'can_approve': refund.status == Refund.Status.REQUESTED and no_payout,
        'can_decline': refund.status == Refund.Status.REQUESTED and no_payout,
        'can_undo': refund.status == Refund.Status.APPROVED and no_payout,
        'can_complete': refund.status == Refund.Status.APPROVED and not second_person,
        'needs_second_person': second_person,
        'payout_pending': refund.status == Refund.Status.APPROVED and not no_payout,
        'payout_declined': refund.status == Refund.Status.PAYOUT_DECLINED,
        # admin only: retry with a new attempt, or record a refund made outside Aria
        'can_resolve': resolvable,
        'changed': changed,
        'toast': _toast(refund, request.GET.get('done')),
        'actions': ACTIONS,
        'max_note': services.MAX_NOTE_LENGTH,
    }


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_GET
def detail_view(request, refund_id):
    refund = get_object_or_404(_detail_queryset(), pk=refund_id)
    return render(request, 'refunds/staff_detail.html', _detail_context(request, refund))


def _detail_url(refund, **params):
    url = reverse('refunds:staff_detail', args=[refund.pk])
    query = '&'.join(f'{k}={v}' for k, v in params.items())
    return f'{url}?{query}' if query else url


def _confirm_page(request, refund, action, status=200, error=''):
    return render(request, 'refunds/staff_confirm.html', {
        'refund': refund, 'action': action, 'copy': ACTIONS[action],
        'expected_version': request.POST.get('expected_version', refund.version),
        'decline_reason': request.POST.get('reason', ''),
        'action_url': reverse(f'refunds:{ACTION_URLS[action]}', args=[refund.pk]),
        'customer': customer_name(refund), 'error': error, 'max_note': services.MAX_NOTE_LENGTH,
    }, status=status)


def _decide(request, refund_id, action):
    actor = current_account(request)
    refund = get_object_or_404(_detail_queryset(), pk=refund_id)
    if not _confirmed(request):
        # no-JS fallback (and any POST that skipped the dialog): ask first, change nothing
        return _confirm_page(request, refund, action)
    version = _version(request.POST.get('expected_version'))
    try:
        if action == 'approve':
            services.approve(refund, actor, version)
            done = 'approved'
        elif action == 'undo':
            services.undo_approval(refund, actor, version)
            done = 'undone'
        elif action == 'decline':
            services.decline(refund, actor, request.POST.get('reason', ''), version)
            done = 'declined'
        elif action == 'retry':
            services.retry_payout(refund, actor, version)
            done = 'refunded'
        elif action == 'outside':
            services.mark_refunded_outside(refund, actor, request.POST.get('reason', ''), version)
            done = 'refunded_outside'
        else:
            # complete() takes no version (a payout retry must stay possible), so check the
            # version the user saw here: never pay out from a page that is out of date
            if version != refund.version:
                raise services.StaleRefund(refund)
            services.complete(refund, actor)
            done = 'refunded'
    except services.StaleRefund:
        return redirect(_detail_url(refund, changed=1))
    except services.PayoutPending:
        messages.error(request, 'The refund may have been sent; retry to confirm.')
        return redirect(_detail_url(refund))
    except services.InvalidRefund as e:
        if action in ('decline', 'outside'):
            return _confirm_page(request, refund, action, status=400, error=str(e))
        messages.error(request, str(e))
        return redirect(_detail_url(refund))
    except services.RefundError as e:
        messages.error(request, str(e))
        return redirect(_detail_url(refund))
    except PermissionDenied:
        raise
    except Refund.DoesNotExist:
        raise Http404
    return redirect(_detail_url(refund, done=done))


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_POST
def approve_view(request, refund_id):
    return _decide(request, refund_id, 'approve')


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_POST
def undo_view(request, refund_id):
    return _decide(request, refund_id, 'undo')


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_POST
def decline_view(request, refund_id):
    return _decide(request, refund_id, 'decline')


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_POST
def complete_view(request, refund_id):
    return _decide(request, refund_id, 'complete')


@role_required(ROLE_ADMIN)
@require_POST
def retry_payout_view(request, refund_id):
    return _decide(request, refund_id, 'retry')


@role_required(ROLE_ADMIN)
@require_POST
def refunded_outside_view(request, refund_id):
    return _decide(request, refund_id, 'outside')


# --- bulk ------------------------------------------------------------------------------------

def _posted_selection(request):
    """[(refund_id, version)] from checkbox values "id:version" (deduplicated, capped)."""
    picked = {}
    for value in request.POST.getlist('refund'):
        rid, _, ver = value.partition(':')
        if rid.isdigit() and ver.isdigit():
            picked.setdefault(int(rid), int(ver))
    return list(picked.items())


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_POST
def bulk_view(request):
    actor = current_account(request)
    action = request.POST.get('action')
    if action not in ('approve', 'decline'):
        messages.error(request, 'Choose Approve or Decline for the selected refunds.')
        return redirect('refunds:staff_queue')
    selection = _posted_selection(request)
    if not selection:
        messages.error(request, 'Select at least one refund first.')
        return redirect('refunds:staff_queue')
    if len(selection) > MAX_BULK:
        messages.error(request, f'Select at most {MAX_BULK} refunds at a time.')
        return redirect('refunds:staff_queue')
    refunds = {r.pk: r for r in Refund.objects.select_related('order', 'account__profile')
               .filter(pk__in=[rid for rid, _ in selection])}
    reason = (request.POST.get('reason') or '').strip()

    if not _confirmed(request) or (action == 'decline' and not reason):
        error = 'Please give a reason for declining.' if _confirmed(request) else ''
        chosen = [refunds[rid] for rid, _ in selection if rid in refunds]
        for r in chosen:
            r.customer = customer_name(r)
            r.picked_version = dict(selection)[r.pk]
        return render(request, 'refunds/staff_bulk_confirm.html', {
            'action': action, 'refunds': chosen, 'reason': reason, 'error': error,
            'total': sum((r.amount for r in chosen), 0), 'max_note': services.MAX_NOTE_LENGTH,
        }, status=400 if error else 200)

    done, skipped = {}, []
    for rid, version in selection:
        refund = refunds.get(rid)
        if refund is None:
            continue
        try:
            if action == 'approve':
                result = services.approve(refund, actor, version)
            else:
                result = services.decline(refund, actor, reason, version)
            done[rid] = (result.version, result.amount)
        except services.StaleRefund:
            skipped.append(f'{refund.reference} (someone else changed it)')
        except services.RefundError as e:
            skipped.append(f'{refund.reference} ({e})')

    verb = 'Approved' if action == 'approve' else 'Declined'
    if done:
        amount = sum((amount for _, amount in done.values()), 0)
        messages.success(request, f'{verb} {len(done)} {"refund" if len(done) == 1 else "refunds"} (CAD {amount:,.2f}).')
        if action == 'approve':
            request.session[BULK_UNDO_KEY] = {
                'versions': {str(k): v for k, (v, _) in done.items()},
                'at': timezone.now().isoformat(), 'actor': actor.pk, 'amount': f'{amount:,.2f}',
            }
    if skipped:
        messages.warning(request, 'Not changed: ' + '; '.join(skipped) + '.')
    return redirect('refunds:staff_queue')


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_POST
def bulk_undo_view(request):
    actor = current_account(request)
    state = _bulk_undo_state(request)
    if state is None:
        messages.error(request, 'The undo window for that bulk approval has ended. '
                                'Undo approvals one at a time from each refund.')
        return redirect('refunds:staff_queue')
    refunds = {r.pk: r for r in Refund.objects.select_related('order', 'account__profile')
               .filter(pk__in=list(state['versions']))}
    if not _confirmed(request):
        chosen = list(refunds.values())
        for r in chosen:
            r.customer = customer_name(r)
        return render(request, 'refunds/staff_bulk_confirm.html', {
            'action': 'undo', 'refunds': chosen, 'total': sum((r.amount for r in chosen), 0),
        })

    undone, skipped = [], []
    for rid, version in state['versions'].items():
        refund = refunds.get(rid)
        if refund is None:
            continue
        try:
            services.undo_approval(refund, actor, version)
            undone.append(refund.reference)
        except services.PayoutPending:
            skipped.append(f'{refund.reference} (the refund may have been sent)')
        except services.StaleRefund:
            skipped.append(f'{refund.reference} (someone else changed it)')
        except services.RefundError as e:
            skipped.append(f'{refund.reference} ({e})')
    request.session.pop(BULK_UNDO_KEY, None)
    if undone:
        messages.success(request, f'Undid {len(undone)} {"approval" if len(undone) == 1 else "approvals"}: '
                                  + ', '.join(undone) + '.')
    if skipped:
        messages.warning(request, 'Not undone: ' + '; '.join(skipped) + '.')
    return redirect('refunds:staff_queue')


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_POST
def assist_toggle_view(request):
    request.session[assist.SESSION_KEY] = request.POST.get('assist') != 'on'
    return redirect(safe_next_url(request, request.POST.get('next'), reverse('refunds:staff_queue')))


# --- admin: duplicate refund flags -----------------------------------------------------------

FLAGS_PER_PAGE = 25


@role_required(ROLE_ADMIN)
@require_GET
def flags_view(request):
    show = request.GET.get('show', 'open')
    qs = DuplicateRefundFlag.objects.select_related('order', 'account__profile', 'matched_refund', 'reviewed_by')
    qs = qs.filter(reviewed=(show == 'reviewed')).order_by('-created_at', '-flag_id')
    try:
        page = min(max(int(request.GET.get('page', 1)), 1), MAX_PAGES)
    except ValueError:
        page = 1
    rows, more = page_of(qs, page, FLAGS_PER_PAGE)
    has_next = more and page < MAX_PAGES
    for flag in rows:
        flag.customer = customer_name(flag)
        attempt = flag.attempt if isinstance(flag.attempt, dict) else {}
        flag.units = sum(q for _, q in attempt.get('items', []) if isinstance(q, int))
    open_count, open_capped = capped_count(DuplicateRefundFlag.objects.filter(reviewed=False))
    return render(request, 'refunds/staff_flags.html', {
        'rows': rows, 'show': show, 'page': page, 'has_next': has_next,
        'open_count': open_count, 'open_capped': open_capped,
    })


@role_required(ROLE_ADMIN)
@require_POST
def flag_review_view(request, flag_id):
    flag = get_object_or_404(DuplicateRefundFlag, pk=flag_id)
    was_reviewed = flag.reviewed
    services.review_duplicate_flag(flag, current_account(request))
    if not was_reviewed:
        messages.success(request, f'Flag on {flag.order.reference} marked as reviewed.')
    return redirect('refunds:flags')
