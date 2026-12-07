"""Staff refund workload (Figma 2183:593 My queue, 2184:635 Team workload). Read-only.

"My queue" figures come from the open refund queue and the reviewer's own RefundEvent rows
(actor = the signed-in account, idx_refund_events_actor_at). "Team workload" is team-level
only: Aria does not rank individual reviewers. Shifts / rosters are not modelled, so the
Figma "who is covering the queue" card is not built.
"""
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db.models import Count, Min, Q
from django.db.models.functions import TruncDate
from django.utils import timezone

from refunds.console import customer_name
from refunds.models import Refund, RefundEvent

from .common import Column, Median, Table, chart, delta, elapsed, hours, pct

WAIT_BUCKETS = (('Under 4 h', 0, 4), ('4–12 h', 4, 12), ('12–24 h', 12, 24), ('24–36 h', 24, 36),
                ('36–48 h', 36, 48), ('Over 48 h', 48, None))
TEAM_PERIODS = {'7d': ('Last 7 days', 7), '30d': ('Last 30 days', 30)}
NEXT_ROWS = 4
MEDIAN_DAYS = 30


def _day_start(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def my_queue(account, reason, now):
    promise = settings.ANALYTICS_REFUND_PROMISE_HOURS
    open_qs = Refund.objects.filter(status=Refund.Status.REQUESTED)
    if reason:
        open_qs = open_qs.filter(reason=reason)
    aggs = {'open': Count('pk'), 'oldest': Min('created_at'),
            'late': Count('pk', filter=Q(created_at__lt=now - timedelta(hours=24)))}
    for v in Refund.RiskLevel.values:
        aggs[f'r_{v}'] = Count('pk', filter=Q(risk_level=v))
    for i, (_, lo, hi) in enumerate(WAIT_BUCKETS):
        cond = Q(created_at__lte=now - timedelta(hours=lo))
        if hi is not None:
            cond &= Q(created_at__gt=now - timedelta(hours=hi))
        aggs[f'b{i}'] = Count('pk', filter=cond)
    agg = open_qs.aggregate(**aggs)                                                        # 1
    by_reason = list(open_qs.values('reason').annotate(n=Count('pk')).order_by('-n', 'reason'))  # 2

    today = _day_start(timezone.localdate(now))
    week = _day_start(timezone.localdate(now) - timedelta(days=timezone.localdate(now).weekday()))
    mine = RefundEvent.objects.filter(actor=account, at__gte=min(today, week)).aggregate(
        approved_today=Count('pk', filter=Q(at__gte=today, action=RefundEvent.Action.APPROVED)),
        declined_today=Count('pk', filter=Q(at__gte=today, action=RefundEvent.Action.DECLINED)),
        approved_week=Count('pk', filter=Q(at__gte=week, action=RefundEvent.Action.APPROVED)),
        declined_week=Count('pk', filter=Q(at__gte=week, action=RefundEvent.Action.DECLINED)),
        undone_week=Count('pk', filter=Q(at__gte=week, action=RefundEvent.Action.APPROVAL_UNDONE)),
        issued_week=Count('pk', filter=Q(at__gte=week, action=RefundEvent.Action.REFUNDED)),
    )                                                                                      # 3
    medians = (Refund.objects.filter(decided_at__gte=now - timedelta(days=MEDIAN_DAYS))
               .annotate(wait=elapsed('decided_at', 'created_at'))
               .aggregate(mine=Median('wait', filter=Q(decided_by=account)), team=Median('wait')))  # 4
    nxt = list(open_qs.select_related('order', 'account__profile')
               .order_by('-risk_score', 'created_at', 'refund_id')[:NEXT_ROWS])            # 5

    total = agg['open']
    labels = dict(Refund.Reason.choices)
    reasons = [{'label': labels.get(r['reason'], r['reason']), 'n': r['n'],
                'bar': round(r['n'] / by_reason[0]['n'] * 100, 1)} for r in by_reason]
    risk = [{'label': lbl, 'level': v, 'n': agg[f'r_{v}'],
             'bar': round(agg[f'r_{v}'] / total * 100, 1) if total else 0}
            for v, lbl in Refund.RiskLevel.choices]
    wait_labels = [b[0] for b in WAIT_BUCKETS]
    wait_values = [agg[f'b{i}'] for i in range(len(WAIT_BUCKETS))]
    oldest_h = hours(now - agg['oldest']) if agg['oldest'] else None
    my_median, team_median = hours(medians['mine']), hours(medians['team'])
    kpis = [
        {'label': 'Awaiting review', 'value': total, 'kind': 'int', 'note': f"{agg['late']} waiting over 24 h"},
        {'label': 'High risk still open', 'value': agg['r_high'], 'kind': 'int',
         'note': 'check order history first'},
        {'label': 'I decided today', 'value': mine['approved_today'] + mine['declined_today'], 'kind': 'int',
         'note': f"{mine['approved_today']} approved · {mine['declined_today']} declined"},
        {'label': 'My median time to decide', 'value': my_median, 'kind': 'hours',
         'delta': delta(my_median, team_median, kind='abs', good='down'),
         'note': f'team {team_median} h · last {MEDIAN_DAYS} days' if team_median is not None
         else f'last {MEDIAN_DAYS} days'},
        {'label': 'Oldest waiting', 'value': oldest_h, 'kind': 'hours',
         'note': (f'{max(promise - oldest_h, 0):.0f} h left · promise {promise} h' if oldest_h is not None
                  and oldest_h < promise else f'past the {promise} h promise' if oldest_h is not None else 'nothing waiting')},
    ]
    next_rows = [{'refund': r, 'customer': customer_name(r), 'reason': r.get_reason_display(),
                  'risk': r.risk_level, 'risk_label': r.get_risk_level_display(),
                  'hours': hours(now - r.created_at)} for r in nxt]
    charts = {'waiting': chart('column', wait_labels, [{'name': 'Open refunds', 'values': wait_values,
                                                        'slot': 1, 'type': 'bar'}],
                               summary=f'{total} open refunds by time since request.',
                               threshold={'index': 4, 'label': f'{promise} h promise'})}
    tables = [
        Table('waiting', 'Open refunds by time waiting', [Column('Waiting'), Column('Refunds', 'int')],
              [list(r) for r in zip(wait_labels, wait_values, strict=True)]),
        Table('reasons', 'Open refunds by reason', [Column('Reason'), Column('Refunds', 'int')],
              [[r['label'], r['n']] for r in reasons]),
        Table('risk', 'Open refunds by risk', [Column('Risk'), Column('Refunds', 'int')],
              [[r['label'], r['n']] for r in risk]),
        Table('mine', 'My decisions this week', [Column('Decision'), Column('Refunds', 'int')],
              [['Approved', mine['approved_week']], ['Declined', mine['declined_week']],
               ['Approval undone', mine['undone_week']], ['Refund issued', mine['issued_week']]]),
    ]
    return {'kpis': kpis, 'reasons': reasons, 'risk': risk, 'next': next_rows, 'mine': mine,
            'charts': charts, 'tables': tables, 'open': total, 'oldest_h': oldest_h,
            'late': sum(wait_values[3:]), 'promise': promise, 'week_start': week}


def team(period, reason, now):
    label, days = TEAM_PERIODS[period]
    promise = timedelta(hours=settings.ANALYTICS_REFUND_PROMISE_HOURS)
    first = timezone.localdate(now) - timedelta(days=days - 1)
    start = _day_start(first)
    prior = start - timedelta(days=days)
    base = Refund.objects.filter(reason=reason) if reason else Refund.objects.all()

    received = {r['day']: r['n'] for r in base.filter(created_at__gte=prior)
                .annotate(day=TruncDate('created_at')).values('day').annotate(n=Count('pk')).order_by()}  # 1
    decided_q = Q(status__in=[Refund.Status.APPROVED, Refund.Status.PAYOUT_DECLINED, Refund.Status.REFUNDED,
                              Refund.Status.DECLINED])
    approved_q = Q(status__in=[Refund.Status.APPROVED, Refund.Status.PAYOUT_DECLINED, Refund.Status.REFUNDED])
    decided = {r['day']: r for r in base.filter(decided_q, decided_at__gte=prior)
               .annotate(day=TruncDate('decided_at'), wait=elapsed('decided_at', 'created_at'))
               .values('day').annotate(n=Count('pk'), approved=Count('pk', filter=approved_q),
                                       declined=Count('pk', filter=Q(status=Refund.Status.DECLINED)),
                                       in_sla=Count('pk', filter=Q(wait__lte=promise)))
               .order_by()}                                                                          # 2
    med = (base.filter(decided_q, decided_at__gte=prior).annotate(wait=elapsed('decided_at', 'created_at'))
           .aggregate(cur=Median('wait', filter=Q(decided_at__gte=start)),
                      prior=Median('wait', filter=Q(decided_at__lt=start))))                         # 3
    backlog = base.filter(status=Refund.Status.REQUESTED).aggregate(
        n=Count('pk'), over=Count('pk', filter=Q(created_at__lt=now - promise)))                     # 4

    first_day, prior_day = first, first - timedelta(days=days)

    def total(source, key, lo, hi):
        out = 0
        for day, row in source.items():
            if lo <= day < hi:
                out += row if key is None else (row.get(key) or 0)
        return out
    today_end = timezone.localdate(now) + timedelta(days=1)
    rec_cur, rec_prev = total(received, None, first_day, today_end), total(received, None, prior_day, first_day)
    dec_cur, dec_prev = total(decided, 'n', first_day, today_end), total(decided, 'n', prior_day, first_day)
    sla_cur, sla_prev = total(decided, 'in_sla', first_day, today_end), total(decided, 'in_sla', prior_day, first_day)
    appr = total(decided, 'approved', first_day, today_end)
    decl = total(decided, 'declined', first_day, today_end)
    sla_pct, sla_prev_pct = pct(sla_cur, dec_cur), pct(sla_prev, dec_prev)
    kpis = [
        {'label': 'Requests received', 'value': rec_cur, 'kind': 'int', 'delta': delta(rec_cur, rec_prev),
         'note': f'vs prior {days} days'},
        {'label': 'Team decisions', 'value': dec_cur, 'kind': 'int', 'delta': delta(dec_cur, dec_prev),
         'note': f'vs prior {days} days'},
        {'label': 'Team median time', 'value': hours(med['cur']), 'kind': 'hours',
         'delta': delta(hours(med['cur']), hours(med['prior']), kind='abs', good='down'),
         'note': f'promise {settings.ANALYTICS_REFUND_PROMISE_HOURS} h'},
        {'label': 'Decided within promise', 'value': sla_pct, 'kind': 'pct',
         'delta': delta(sla_pct, sla_prev_pct, kind='pts'), 'note': f'{settings.ANALYTICS_REFUND_PROMISE_HOURS} h'},
        {'label': 'Open now', 'value': backlog['n'], 'kind': 'int',
         'note': f"{backlog['over']} past the promise"},
    ]
    days_list = [first_day + timedelta(days=i) for i in range(days)]
    labels = [f'{d:%a} {d.day}' if days <= 7 else f'{d:%b} {d.day}' for d in days_list]
    rec_values = [received.get(d, 0) for d in days_list]
    dec_values = [(decided.get(d) or {}).get('n', 0) for d in days_list]
    charts = {'flow': chart('column', labels, [
        {'name': 'Received', 'values': rec_values, 'slot': 1, 'type': 'bar'},
        {'name': 'Decided', 'values': dec_values, 'slot': 2, 'type': 'bar'}],
        summary=f'Refund requests received and decided per day, {label.lower()}.')}
    split = [{'label': 'Approved', 'n': appr, 'pct': pct(appr, dec_cur), 'tone': 'success'},
             {'label': 'Declined', 'n': decl, 'pct': pct(decl, dec_cur), 'tone': 'error'}]
    tables = [
        Table('flow', 'Refund requests received and decided per day', [
            Column('Day'), Column('Received', 'int'), Column('Decided', 'int')],
              [list(r) for r in zip(labels, rec_values, dec_values, strict=True)]),
        Table('split', 'How the team decided', [Column('Decision'), Column('Refunds', 'int'), Column('Share %', 'pct')],
              [[s['label'], s['n'], s['pct']] for s in split]),
    ]
    return {'kpis': kpis, 'charts': charts, 'split': split, 'decided': dec_cur, 'label': label,
            'first_day': first_day, 'tables': tables, 'backlog': backlog,
            'net': rec_cur - dec_cur}
