"""Number formatting for the analytics screens (amounts are CAD; see analytics/business.py)."""
from datetime import date, datetime
from decimal import Decimal

from django import template
from django.contrib.humanize.templatetags.humanize import intcomma
from django.utils import timezone

register = template.Library()

MINUS = '\u2212'


def _num(value):
    return float(value) if isinstance(value, (Decimal, int, float)) else None


@register.filter
def money(value, places=2):
    """CAD 1,234.56 (negative: −CAD 1,234.56). '—' when there is no value."""
    n = _num(value)
    if n is None:
        return '—'
    text = f'CAD {intcomma(f"{abs(n):.{int(places)}f}")}'
    return f'{MINUS}{text}' if n < 0 else text


@register.filter
def money_short(value):
    """CAD 12.7M / CAD 908K / CAD 123 for KPI tiles (the table view has exact amounts)."""
    n = _num(value)
    if n is None:
        return '—'
    sign = MINUS if n < 0 else ''
    a = abs(n)
    if a >= 1_000_000:
        body = f'{a / 1_000_000:.2f}M'
    elif a >= 10_000:
        body = f'{a / 1_000:.0f}K'
    elif a >= 1_000:
        body = f'{a / 1_000:.1f}K'
    else:
        body = f'{a:.0f}'
    return f'{sign}CAD {body}'


@register.filter
def amount(value):
    """1,234.56 / −1,234.56 (column already says CAD)."""
    n = _num(value)
    if n is None:
        return '—'
    text = intcomma(f'{abs(n):.2f}')
    return f'{MINUS}{text}' if n < 0 else text


@register.filter
def kpi(value, kind):
    if value is None:
        return '—'
    if kind == 'money':
        return money_short(value)
    if kind == 'pct':
        return f'{float(value):.1f}%'.replace('.0%', '%')
    if kind == 'hours':
        return f'{float(value):.1f} h'
    return intcomma(value)


@register.filter
def delta_text(d):
    """Arrow + amount; the arrow and words carry direction (never colour alone)."""
    if not d:
        return ''
    arrow = {'up': '▲', 'down': '▼', 'flat': '■'}[d['dir']]
    unit = {'pct': '%', 'pts': ' pts', 'abs': ''}[d['kind']]
    return f'{arrow} {d["value"]:g}{unit}'


@register.filter
def delta_words(d):
    if not d:
        return ''
    if d['dir'] == 'flat':
        return 'unchanged'
    return ('up' if d['dir'] == 'up' else 'down') + (', better' if d['tone'] == 'good' else ', worse')


@register.filter
def cell(value, kind):
    """Table cell by column kind (analytics.common.Column)."""
    if value is None or value == '':
        return '—'
    if kind == 'money':
        return amount(value)
    if kind == 'pct':
        return f'{float(value):.1f}'
    if kind in ('hours', 'days'):
        return f'{float(value):.1f}'
    if kind == 'int':
        return intcomma(value)
    if kind == 'date' or isinstance(value, (date, datetime)):
        if isinstance(value, datetime):
            value = timezone.localtime(value)
            return f'{value:%Y-%m-%d %H:%M}'
        return value.isoformat() if isinstance(value, date) else value
    if isinstance(value, Decimal):
        return amount(value)
    if isinstance(value, float):
        return f'{value:,.1f}'
    if isinstance(value, int):
        return intcomma(value)
    return value


@register.filter
def signed_pct(value):
    if value is None:
        return '—'
    return f'{value:.1f}%'
