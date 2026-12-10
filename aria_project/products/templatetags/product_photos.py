"""{% load product_photos %} ... {% static product|product_photo %}: the product's own photo, else
the photo its type maps to (products/photos.py), else a default photo; never empty."""
from django import template

from products.photos import DEFAULT_PHOTO, display_photo

register = template.Library()


@register.filter
def product_photo(product):
    return display_photo(product) if product is not None else DEFAULT_PHOTO
