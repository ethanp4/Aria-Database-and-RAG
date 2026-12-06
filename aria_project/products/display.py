"""Storefront display helpers: current (promotional) prices and photos for product cards.

Never exposes Product.cost: templates only get price_now / on_sale added here.
"""
from datetime import timedelta

from django.core.cache import cache
from django.db.models import Sum
from django.utils import timezone

from orders.pricing import current_prices

from .models import Product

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


# {category_id: static image path} from the first active product with a photo in each category
def category_photos(categories):
    ids = [c.pk for c in categories]
    rows = (Product.objects.filter(is_active=True, category_id__in=ids).exclude(image='')
            .order_by('category_id', 'product_id').values_list('category_id', 'image')[:500])
    photos = {}
    for category_id, image in rows:
        photos.setdefault(category_id, image)
    return photos


# the 7-day sales aggregate scans every order item of the week; at 1M orders/month it must
# not run per page view. Only the product ids are cached; the products themselves (active
# flag, stock, promotion price) are read fresh on every render.
POPULAR_CACHE_SECONDS = 30 * 60


def _popular_cache_key(limit, days):
    return f'products:popular:v1:{limit}:{days}'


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


# best sellers of the last `days` days (by units), topped up with photographed products
def popular_products(limit=4, days=7):
    key = _popular_cache_key(limit, days)
    ids = cache.get(key)
    if ids is None:
        ids = _popular_ids(limit, days)
        cache.set(key, ids, POPULAR_CACHE_SECONDS)
    # fresh read: a product deactivated since the ids were cached is left out
    found = {p.pk: p for p in Product.objects.filter(pk__in=ids, is_active=True).select_related('category')}
    return with_prices([found[pk] for pk in ids if pk in found])
