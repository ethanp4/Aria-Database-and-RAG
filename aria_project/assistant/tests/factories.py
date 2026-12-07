"""Synthetic catalogue for the assistant tests (Figma 2104:39 size chart values)."""
from decimal import Decimal

from products.models import Category, Product

WETSUIT_CHART = [
    {'size': 'S', 'height_cm': '164-172', 'weight_kg': '55-65', 'chest_cm': '86-91', 'waist_cm': '71-76'},
    {'size': 'M', 'height_cm': '170-178', 'weight_kg': '65-75', 'chest_cm': '91-96', 'waist_cm': '76-81'},
    {'size': 'MT', 'height_cm': '175-183', 'weight_kg': '70-80', 'chest_cm': '96-101', 'waist_cm': '81-86'},
    {'size': 'L', 'height_cm': '178-186', 'weight_kg': '80-90', 'chest_cm': '101-106', 'waist_cm': '86-91'},
    {'size': 'XL', 'height_cm': '183-191', 'weight_kg': '90-100', 'chest_cm': '106-111', 'waist_cm': '91-96'},
]
BCD_CHART = [
    {'size': 'S', 'chest_cm': '86-96', 'height_cm': '158-170'},
    {'size': 'M', 'chest_cm': '96-106', 'height_cm': '168-180'},
    {'size': 'L', 'chest_cm': '106-116', 'height_cm': '178-190'},
]


def category(name='Buoyancy & Exposure'):
    return Category.objects.get_or_create(name=name)[0]


def product(sku, name, price='100.00', stock=10, **fields):
    fields.setdefault('category', category())
    return Product.objects.create(sku=sku, name=name, unit_price=Decimal(price), stock_quantity=stock,
                                  reorder_level=3, **fields)


def family(slug, name, chart, sizes, price='279.95', stock=8, **attributes):
    """One SKU per size, sharing attributes['family'] and the chart (catalogue.py convention)."""
    made = {}
    for size in sizes:
        made[size] = product(f'{slug}-{size}'.upper(), f'{name} — {size}', price=price, stock=stock,
                             size_chart=chart, attributes={'family': slug, 'size': size, **attributes})
    return made
