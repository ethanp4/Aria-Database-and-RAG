"""Storefront display helpers: current (promotional) prices and photos for product cards.

Never exposes Product.cost: templates only get price_now / on_sale added here.
"""
from datetime import timedelta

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


# best sellers of the last `days` days (by units), topped up with photographed products
def popular_products(limit=4, days=7):
    since = timezone.now() - timedelta(days=days)
    from orders.models import OrderItem  # orders imports products; avoid an import cycle
    top_ids = list(
        OrderItem.objects.filter(order__created_at__gte=since, order__status__in=SOLD_STATUSES,
                                 product__is_active=True)
        .values('product').annotate(units=Sum('quantity')).order_by('-units', 'product')
        .values_list('product', flat=True)[:limit]
    )
    found = {p.pk: p for p in Product.objects.filter(pk__in=top_ids).select_related('category')}
    products = [found[pk] for pk in top_ids if pk in found]
    if len(products) < limit:
        # top up with one photographed product per category, so the row stays varied
        seen = {p.category_id for p in products}
        candidates = (Product.objects.filter(is_active=True).exclude(image='').exclude(pk__in=top_ids)
                      .select_related('category').order_by('category_id', 'product_id')[:200])
        for product in candidates:
            if len(products) >= limit:
                break
            if product.category_id not in seen:
                seen.add(product.category_id)
                products.append(product)
    return with_prices(products)
