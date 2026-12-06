"""Back-office console Home (Figma Data Screen 2141:190) and the staff list of customer
support messages. Staff and admin only; read-only.
"""
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from accounts.models import ROLE_ADMIN, ROLE_STAFF
from accounts.permissions import current_account, role_required
from core.models import SupportMessage
from refunds.console import MAX_PAGES, capped_count, home_stats, page_of
from refunds.models import DuplicateRefundFlag

SUPPORT_PER_PAGE = 25


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_GET
def home_view(request):
    now = timezone.now()
    stats = home_stats(now)
    new_messages, messages_capped = capped_count(SupportMessage.objects.filter(status=SupportMessage.Status.NEW))
    context = {
        **stats,
        'today': now,
        'new_messages': new_messages,
        'messages_capped': messages_capped,
    }
    if current_account(request).account_type == ROLE_ADMIN:
        context['open_flags'], context['flags_capped'] = capped_count(
            DuplicateRefundFlag.objects.filter(reviewed=False))
    return render(request, 'console/home.html', context)


@role_required(ROLE_STAFF, ROLE_ADMIN)
@require_GET
def support_list_view(request):
    status = request.GET.get('status', SupportMessage.Status.NEW)
    if status not in SupportMessage.Status.values and status != 'all':
        status = SupportMessage.Status.NEW
    qs = SupportMessage.objects.select_related('order').order_by('-created_at', '-message_id')
    if status != 'all':
        qs = qs.filter(status=status)
    try:
        page = min(max(int(request.GET.get('page', 1)), 1), MAX_PAGES)
    except ValueError:
        page = 1
    rows, more = page_of(qs, page, SUPPORT_PER_PAGE)
    return render(request, 'console/support.html', {
        'rows': rows,
        'status': status,
        'statuses': [('all', 'All'), *SupportMessage.Status.choices],
        'page': page,
        'has_next': more and page < MAX_PAGES,
        'first_row': (page - 1) * SUPPORT_PER_PAGE + 1,
        'last_row': (page - 1) * SUPPORT_PER_PAGE + len(rows),
    })
