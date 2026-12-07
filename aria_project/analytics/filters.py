"""Dashboard filters (date range, compare period, country) parsed from the query string.

Every window is a half-open [start, end) range of aware datetimes on `created_at`-style
columns, so the existing created_at indexes stay usable. Custom ranges are capped at
366 days to keep each aggregate bounded.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from django.utils import timezone

PERIODS = {
    '30d': 'Last 30 days',
    'qtd': 'Quarter to date',
    'ytd': 'Year to date',
    '12m': 'Last 12 months',
    'custom': 'Custom dates',
}
COMPARES = {
    'prev': 'Previous period',
    'yoy': 'Same dates last year',
    'none': 'No comparison',
}
COUNTRIES = {'all': 'Canada + US', 'CA': 'Canada', 'US': 'United States'}
MAX_CUSTOM_DAYS = 366


def _aware(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def _year_back(day):
    try:
        return day.replace(year=day.year - 1)
    except ValueError:  # Feb 29
        return day.replace(year=day.year - 1, day=28)


def _parse_date(value):
    try:
        return datetime.strptime((value or '').strip(), '%Y-%m-%d').date()
    except ValueError:
        return None


@dataclass
class Window:
    start: datetime
    end: datetime

    @property
    def days(self):
        return max((self.end - self.start).total_seconds() / 86400, 1 / 24)

    @property
    def last_day(self):
        return timezone.localtime(self.end - timedelta(microseconds=1)).date()

    @property
    def first_day(self):
        return timezone.localtime(self.start).date()

    def label(self):
        a, b = self.first_day, self.last_day
        if a.year == b.year:
            return f'{a:%b} {a.day} – {b:%b} {b.day}, {b.year}'
        return f'{a:%b} {a.day}, {a.year} – {b:%b} {b.day}, {b.year}'

    def q(self, field_name):
        from django.db.models import Q
        return Q(**{f'{field_name}__gte': self.start, f'{field_name}__lt': self.end})


@dataclass
class Filters:
    period: str = 'qtd'
    compare: str = 'prev'
    country: str = 'all'
    date_from: date | None = None
    date_to: date | None = None
    now: datetime = None
    errors: list = field(default_factory=list)
    # set by business.apply_comparison_coverage when the requested comparison window has too
    # little data to compare with (e.g. last year before the store's data starts): every tab
    # then shows "No comparison data" instead of a misleading percentage
    comparison_missing: bool = False

    @classmethod
    def from_query(cls, params, now=None, default_period='qtd'):
        now = now or timezone.now()
        f = cls(now=now)
        f.period = params.get('period') if params.get('period') in PERIODS else default_period
        f.country = params.get('country') if params.get('country') in COUNTRIES else 'all'
        f.date_from = _parse_date(params.get('from'))
        f.date_to = _parse_date(params.get('to'))
        if (params.get('from') and f.date_from is None) or (params.get('to') and f.date_to is None):
            f.errors.append('Use a date like 2026-12-01.')
        if f.period == 'custom' or (f.date_from and params.get('period') in (None, '', 'custom')):
            f.period = 'custom'
            today = timezone.localdate(now)
            f.date_to = min(f.date_to or today, today)
            f.date_from = f.date_from or f.date_to - timedelta(days=29)
            if f.date_from > f.date_to:
                f.errors.append('The start date is after the end date.')
                f.date_from = f.date_to - timedelta(days=29)
            if (f.date_to - f.date_from).days >= MAX_CUSTOM_DAYS:
                f.errors.append(f'Custom ranges are limited to {MAX_CUSTOM_DAYS} days.')
                f.date_from = f.date_to - timedelta(days=MAX_CUSTOM_DAYS - 1)
        default_compare = 'yoy' if f.period in ('ytd', '12m') else 'prev'
        f.compare = params.get('compare') if params.get('compare') in COMPARES else default_compare
        return f

    # --- windows ---------------------------------------------------------------------------

    @property
    def current(self):
        today = timezone.localdate(self.now)
        if self.period == 'custom':
            return Window(_aware(self.date_from), _aware(self.date_to + timedelta(days=1)))
        if self.period == '30d':
            return Window(_aware(today - timedelta(days=29)), self.now)
        if self.period == 'ytd':
            return Window(_aware(today.replace(month=1, day=1)), self.now)
        if self.period == '12m':
            return Window(_aware(today - timedelta(days=364)), self.now)
        q_month = (today.month - 1) // 3 * 3 + 1
        return Window(_aware(today.replace(month=q_month, day=1)), self.now)

    # comparison windows are whole days: the same number of calendar days as the current
    # window (whose last day may still be in progress)
    @property
    def comparison(self):
        if self.comparison_missing:
            return None
        return self.requested_comparison

    @property
    def requested_comparison(self):
        """The comparison window the filters ask for, whether or not it has data."""
        if self.compare == 'none':
            return None
        if self.compare == 'yoy':
            return self.last_year
        cur = self.current
        n = (cur.last_day - cur.first_day).days + 1
        return Window(_aware(cur.first_day - timedelta(days=n)), _aware(cur.first_day))

    @property
    def last_year(self):
        cur = self.current
        return Window(_aware(_year_back(cur.first_day)),
                      _aware(_year_back(cur.last_day) + timedelta(days=1)))

    @property
    def country_code(self):
        return None if self.country == 'all' else self.country

    # --- labels / keys ---------------------------------------------------------------------

    @property
    def period_label(self):
        if self.period == 'custom':
            return 'Custom dates'
        if self.period == 'qtd':
            today = timezone.localdate(self.now)
            return f'Q{(today.month - 1) // 3 + 1} {today.year} to date'
        if self.period == 'ytd':
            return f'{timezone.localdate(self.now).year} year to date'
        return PERIODS[self.period]

    @property
    def compare_label(self):
        if self.comparison_missing:
            return f'no comparison data for {self.requested_comparison.label()}'
        cmp = self.comparison
        return f'compared with {cmp.label()}' if cmp else 'no comparison'

    @property
    def compare_short(self):
        if self.comparison_missing:
            return ''
        return {'prev': 'prior period', 'yoy': 'last year'}.get(self.compare, '')

    @property
    def country_label(self):
        return COUNTRIES[self.country]

    def cache_key(self, tab, extra=''):
        cur = self.current
        # the window end moves with "now"; the 10-minute TTL bounds how stale it gets
        return (f'analytics:v2:{tab}:{self.period}:{self.compare}:{self.country}:'
                f'{cur.first_day:%Y%m%d}:{cur.last_day:%Y%m%d}:{extra}')

    def querystring(self):
        from django.http import QueryDict
        q = QueryDict(mutable=True)
        q['period'] = self.period
        q['compare'] = self.compare
        q['country'] = self.country
        if self.period == 'custom':
            q['from'] = self.date_from.isoformat()
            q['to'] = self.date_to.isoformat()
        return q.urlencode()
