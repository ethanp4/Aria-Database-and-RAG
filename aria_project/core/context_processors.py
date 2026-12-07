from accounts.models import ROLE_ADMIN, ROLE_STAFF
from accounts.permissions import current_account
from products.categories import NAV_CATEGORIES
from products.models import Category

# console tab (templates/_console_nav.html) for each staff/admin view name prefix
CONSOLE_TABS = (
    ('console:', 'home'),
    ('orders:staff', 'orders'),
    ('products:', 'products'),
    ('refunds:', 'refunds'),
    ('analytics:', 'insights'),
)


# help bar (templates/base.html, Figma 2325:340): where the shopper is, by view name.
# Unlisted views fall back to the site name; a template can override {% block help_location %}.
HELP_LOCATIONS = {
    'core:home': 'Home',
    'core:contact': 'Contact staff',
    'core:contact_sent': 'Contact staff',
    'core:help': 'Help',
    'products:browse': 'Shop',
    'products:detail': 'Product',
    'cart:detail': 'Cart',
    'cart:checkout': 'Checkout',
    'orders:history': 'My orders',
    'orders:detail': 'Order',
    'orders:guest_detail': 'Order',
    'orders:lookup': 'Find my order',
    'refunds:request': 'Request a refund',
    'refunds:detail': 'Refund',
    'accounts:login': 'Sign in',
    'accounts:register': 'Create account',
    'accounts:update_profile': 'Profile',
    'accounts:verify_email': 'Verify email',
    'accounts:resend_verification': 'Verify email',
    'accounts:address_list': 'Addresses',
    'accounts:address_create': 'Addresses',
    'accounts:address_edit': 'Addresses',
    'accounts:address_delete': 'Addresses',
    'chat:ask': 'Ask Aria',
}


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
        'help_location': HELP_LOCATIONS.get(view_name, 'Aria') if shopper else '',
    }
