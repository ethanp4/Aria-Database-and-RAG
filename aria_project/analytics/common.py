"""Shared pieces for the analytics aggregates: status sets, a Postgres median, deltas,
day/week bucketing, chart specs (rendered by static/js/charts.js) and table definitions
(the accessible data page and the CSV export use the same tables).
"""
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Aggregate, DurationField, ExpressionWrapper, F
from django.utils import timezone

from orders.models import Order

# payment captured: these orders were sales (refunds are subtracted separately)
PAID_STATUSES = (Order.Status.CONFIRMED, Order.Status.SHIPPED, Order.Status.DELIVERED,
                 Order.Status.REFUNDED)
ZERO = Decimal('0.00')


class Median(Aggregate):
    """percentile_cont(0.5) (Postgres ordered-set aggregate); supports filter=."""
    function = 'percentile_cont'
    name = 'Median'
    template = '%(function)s(0.5) WITHIN GROUP (ORDER BY %(expressions)s)%(filter)s'
    allow_distinct = False


def elapsed(later, earlier):
    return ExpressionWrapper(F(later) - F(earlier), output_field=DurationField())


def hours(td):
    return None if td is None else round(td.total_seconds() / 3600, 1)


def estimates():
    return settings.ANALYTICS_ESTIMATES


def dec(value):
    return Decimal(value or 0)


def pct(part, whole, places=1):
    if not whole:
        return None
    return round(float(part) / float(whole) * 100, places)


def delta(cur, cmp, kind='pct', good='up'):
    """Change vs the comparison period for a KPI tile.

    kind='pct' -> relative % change; 'pts' -> percentage-point difference; 'abs' -> plain
    difference. Returns None when there is nothing to compare with. `tone` is good/bad by
    whether up is good; the template also prints an arrow and words (never colour alone).
    """
    if cmp is None or cur is None:
        return None
    if kind == 'pct':
        if not cmp:
            return None
        value = (float(cur) - float(cmp)) / float(cmp) * 100
    else:
        value = float(cur) - float(cmp)
    direction = 'up' if value > 0.05 else 'down' if value < -0.05 else 'flat'
    tone = 'neutral' if direction == 'flat' else ('good' if (direction == good) else 'bad')
    return {'value': round(abs(value), 1), 'dir': direction, 'tone': tone, 'kind': kind}


def local_day(dt):
    return timezone.localtime(dt).date()


def day_range(window):
    day, last = window.first_day, window.last_day
    out = []
    while day <= last:
        out.append(day)
        day += timedelta(days=1)
    return out


def weeks(window):
    """Week buckets (Mon-start) covering the window: [(label, first_day, last_day)]."""
    days = day_range(window)
    if not days:
        return []
    out = []
    start = days[0] - timedelta(days=days[0].weekday())
    while start <= days[-1]:
        first = max(start, days[0])
        last = min(start + timedelta(days=6), days[-1])
        out.append((f'{first:%b} {first.day}', first, last))
        start += timedelta(days=7)
    return out


def bucket_weeks(window, by_day, key):
    """Sum by_day[day][key] into week buckets -> (labels, values)."""
    labels, values = [], []
    for label, first, last in weeks(window):
        total = 0
        day = first
        while day <= last:
            total += (by_day.get(day) or {}).get(key) or 0
            day += timedelta(days=1)
        labels.append(label)
        values.append(total)
    return labels, values


# --- chart specs (json_script -> static/js/charts.js) -------------------------------------

def chart(kind, categories, series, fmt='count', summary='', highlight=None, threshold=None,
          y_title=''):
    """kind: 'column' (one or more bar series side by side), 'stacked', or 'column_line'.
    series: [{'name', 'values', 'slot' (1-3), 'type': 'bar'|'line'}]. Values are floats."""
    return {
        'kind': kind,
        'categories': [str(c) for c in categories],
        'series': [{**s, 'values': [None if v is None else float(v) for v in s['values']]}
                   for s in series],
        'format': fmt,
        'summary': summary,
        'highlight': highlight,
        'threshold': threshold,
        'yTitle': y_title,
    }


# --- tables (data page + CSV) -------------------------------------------------------------

@dataclass
class Column:
    label: str
    kind: str = 'text'   # text | int | money | pct | hours | date | days


@dataclass
class Table:
    id: str
    title: str
    columns: list
    rows: list = field(default_factory=list)
    note: str = ''
