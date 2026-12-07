"""Template helpers shared by the storefront and back-office screens."""
import math

from django import template

register = template.Library()


@register.filter
def width_class(value):
    """A bar width as a CSS class: 42.4 -> 'u-w-42' (0-100, see .u-w-* in static/css/aria.css).

    Bars use a class, not style="width: ..%": the Content-Security-Policy allows no inline styles.
    """
    try:
        pct = round(float(value))
    except (TypeError, ValueError):
        pct = 0
    return f'u-w-{min(100, max(0, pct))}'


@register.filter
def segment_class(value):
    """Like width_class, for one segment of a stacked bar: rounds DOWN, so segments whose
    percentages sum to 100 can never add up to more than 100 (33.5 x 3 would round to 102)."""
    try:
        pct = math.floor(float(value))
    except (TypeError, ValueError, OverflowError):
        pct = 0
    return f'u-w-{min(100, max(0, pct))}'
