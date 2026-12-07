"""Template helpers shared by the storefront and back-office screens."""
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
