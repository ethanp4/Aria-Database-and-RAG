from accounts.models import ROLE_ADMIN, ROLE_STAFF
from accounts.permissions import current_account
from products.models import Category

# storefront header, landing "Shop by category" and landing footer (Figma D-00: one row)
NAV_CATEGORIES = 6

# console tab (templates/_console_nav.html) for each staff/admin view name prefix
CONSOLE_TABS = (
    ('console:', 'home'),
    ('orders:staff', 'orders'),
    ('products:', 'products'),
    ('refunds:', 'refunds'),
    ('analytics:', 'insights'),
)


def _console_tab(view_name):
    for prefix, tab in CONSOLE_TABS:
        if view_name.startswith(prefix):
            return tab
    return ''


# site shell (base.html): admin flag for role nav, storefront category links, console tab.
# Categories are only loaded for shoppers; staff/admin see the console nav instead.
def site_nav(request):
    account = current_account(request)
    is_admin = account is not None and account.account_type == ROLE_ADMIN
    shopper = account is None or account.account_type not in (ROLE_STAFF, ROLE_ADMIN)
    # lazy queryset: only queried by templates that render the storefront nav
    categories = (Category.objects.order_by('position', 'name')[:NAV_CATEGORIES] if shopper
                  else Category.objects.none())
    view_name = getattr(getattr(request, 'resolver_match', None), 'view_name', '') or ''
    return {
        'is_admin_viewer': is_admin,
        'nav_categories': categories,
        'current_view': view_name,
        'console_tab': '' if shopper else _console_tab(view_name),
        'viewer_name': account.username if account is not None else '',
    }
