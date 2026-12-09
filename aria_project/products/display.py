"""Storefront display helpers: current (promotional) prices and photos for product cards.

Never exposes Product.cost: templates only get price_now / on_sale added here.
"""
import uuid
from datetime import timedelta

from django.core.cache import cache
from django.db.models import Sum
from django.utils import timezone

from orders.pricing import current_prices

from .models import Product
from .photos import DEFAULT_PHOTO

# order statuses that count as a sale for "Popular this week"
SOLD_STATUSES = ('CONFIRMED', 'SHIPPED', 'DELIVERED')


# list of products with .price_now (promotional or list) and .on_sale; one promotions query
def with_prices(products):
    products = list(products)
    prices = current_prices(products)
    for product in products:
        product.price_now = prices[product.pk]
        product.on_sale = product.price_now < product.unit_price
    return products


# a real photo for a category none of whose products is photographed yet (never a text tile)
DEFAULT_CATEGORY_PHOTO = DEFAULT_PHOTO


# {category_id: static image path} from the first active product with a photo in each category;
# categories without one get DEFAULT_CATEGORY_PHOTO. One row per category (DISTINCT ON), so a big
# category never crowds the others out of the result.
def category_photos(categories):
    ids = [c.pk for c in categories]
    rows = (Product.objects.filter(is_active=True, category_id__in=ids).exclude(image='')
            .order_by('category_id', 'product_id').distinct('category_id')
            .values_list('category_id', 'image'))
    photos = dict(rows)
    for category_id in ids:
        photos.setdefault(category_id, DEFAULT_CATEGORY_PHOTO)
    return photos


# sets .photo on each product: its own image, else its category's photo (landing cards)
def with_photos(products):
    categories = {p.category for p in products if p.category is not None}
    photos = category_photos(categories)
    for product in products:
        product.photo = product.image or photos.get(product.category_id, DEFAULT_CATEGORY_PHOTO)
    return products


# attribute -> subtitle text; '{}' is the value. Keys not listed show the value alone.
SUBTITLE_FORMATS = {
    'thickness_mm': '{} mm', 'lumens': '{} lumens', 'depth_rating': 'Rated to {}', 'lens': '{} lens',
    'skirt': '{} skirt', 'blade': '{} blade', 'sole': '{} sole', 'fit': '{} fit',
    'air_integration': '{} air integration', 'size': 'Size {}',
}
SUBTITLE_SKIP = {'family'}  # internal grouping key, not for shoppers


# short card subtitle from catalogue attributes, e.g. "Single lens · Clear silicone skirt" or
# "Split blade · Size M" (the size always shows); no usable attributes -> the category's label
def card_subtitle(product, limit=2):
    attributes = product.attributes if isinstance(product.attributes, dict) else {}

    def text(key):
        value = attributes.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int, float)) or not str(value).strip():
            return ''
        formatted = SUBTITLE_FORMATS.get(key, '{}').format(value)
        return formatted[:1].upper() + formatted[1:]

    parts = [t for t in (text(k) for k in attributes if k not in SUBTITLE_SKIP and k != 'size') if t]
    size = text('size')
    parts = parts[:limit - 1] + [size] if size else parts[:limit]
    if parts:
        return ' · '.join(parts)
    return product.category.short_name if product.category is not None else ''


# the 7-day sales aggregate scans every order item of the week; at 1M orders/month it must
# not run per page view. Only the product ids are cached; the products themselves (active
# flag, stock, promotion price) are read fresh on every render.
POPULAR_CACHE_SECONDS = 30 * 60
# B-M10: once the ids are older than POPULAR_CACHE_SECONDS one worker rebuilds them under a short
# lock while the others keep serving the stale ids (kept this long past their freshness)
POPULAR_STALE_SECONDS = 24 * 60 * 60
POPULAR_LOCK_SECONDS = 60


def _popular_cache_key(limit, days):
    return f'products:popular:v3:{limit}:{days}'


def cached_stale_while_rebuild(key, build, fresh_seconds, stale_seconds=POPULAR_STALE_SECONDS,
                               lock_seconds=POPULAR_LOCK_SECONDS):
    """The cache holds build()'s value with its fresh-until time. Once it is stale, the worker that
    wins `cache.add` of `key:rebuild` (atomic in the database and local-memory caches) rebuilds it
    and every other worker serves the stale value meanwhile. With nothing cached yet (cold) the
    caller builds it itself. The lock holds a per-call token and is released only by its owner, so
    a rebuild that outlives lock_seconds never deletes the next holder's lock."""
    entry = cache.get(key)
    now = timezone.now().timestamp()
    if entry is not None and entry['fresh_until'] > now:
        return entry['value']
    lock, token = f'{key}:rebuild', uuid.uuid4().hex
    owner = cache.add(lock, token, lock_seconds)
    if not owner and entry is not None:
        return entry['value']
    try:
        value = build()
        cache.set(key, {'value': value, 'fresh_until': now + fresh_seconds}, fresh_seconds + stale_seconds)
    finally:
        if owner and cache.get(lock) == token:
            cache.delete(lock)
    return value


def _popular_ids(limit, days):
    since = timezone.now() - timedelta(days=days)
    from orders.models import OrderItem  # orders imports products; avoid an import cycle
    top_ids = list(
        OrderItem.objects.filter(order__created_at__gte=since, order__status__in=SOLD_STATUSES,
                                 product__is_active=True)
        .values('product').annotate(units=Sum('quantity')).order_by('-units', 'product')
        .values_list('product', flat=True)[:limit]
    )
    if len(top_ids) < limit:
        # top up with one photographed product per category, so the row stays varied
        seen = set(Product.objects.filter(pk__in=top_ids).values_list('category_id', flat=True))
        candidates = (Product.objects.filter(is_active=True).exclude(image='').exclude(pk__in=top_ids)
                      .order_by('category_id', 'product_id').values_list('pk', 'category_id')[:200])
        for pk, category_id in candidates:
            if len(top_ids) >= limit:
                break
            if category_id not in seen:
                seen.add(category_id)
                top_ids.append(pk)
    return top_ids


# candidates per list: the top POPULAR_POOL best sellers, of which `limit` are shown
POPULAR_POOL = 12


# photographed products (own image) first, keeping the sales order within each group; a sold-out
# product never leads while an in-stock one is in the pool
def _rank_for_display(products):
    ranked = sorted(products, key=lambda p: not p.image)  # stable sort
    if ranked and ranked[0].stock_quantity <= 0:
        lead = next((p for p in ranked if p.stock_quantity > 0), None)
        if lead is not None:
            ranked.remove(lead)
            ranked.insert(0, lead)
    return ranked


# best sellers of the last `days` days (by units, topped up with photographed products): the top
# POPULAR_POOL, photographed first, `limit` shown
def popular_products(limit=4, days=7):
    pool = max(limit, POPULAR_POOL)
    ids = cached_stale_while_rebuild(_popular_cache_key(limit, days), lambda: _popular_ids(pool, days),
                                     POPULAR_CACHE_SECONDS)
    # fresh read: a product deactivated since the ids were cached is left out; stock is current
    found = {p.pk: p for p in Product.objects.filter(pk__in=ids, is_active=True).select_related('category')}
    ranked = _rank_for_display([found[pk] for pk in ids if pk in found])
    return with_prices(ranked[:limit])
