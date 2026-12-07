"""Short menu labels and display order for the seeded categories (products/categories.py)."""
from django.db import migrations

# frozen copy of products.categories.STOREFRONT at the time of this migration
STOREFRONT = {
    'Masks & Snorkels': (1, 'Masks & snorkels'),
    'Fins & Boots': (2, 'Fins'),
    'Wetsuits & Exposure': (3, 'Wetsuits'),
    'Buoyancy & Exposure': (3, 'Buoyancy'),
    'Dive Computers & Instruments': (4, 'Dive computers'),
    'Dive Lights': (5, 'Lights'),
    'BCDs': (6, 'BCDs'),
    'Regulators & Air': (7, 'Regulators'),
    'Accessories & Safety': (8, 'Accessories'),
    'Safety & Surface Gear': (8, 'Safety'),
}


def label_categories(apps, schema_editor):
    Category = apps.get_model('products', 'Category')
    for name, (position, label) in STOREFRONT.items():
        # only rows nobody has labelled yet
        Category.objects.filter(name=name, nav_label='').update(nav_label=label, position=position)


class Migration(migrations.Migration):

    dependencies = [
        ('products', '0007_category_nav_label_position'),
    ]

    operations = [
        migrations.RunPython(label_categories, migrations.RunPython.noop),
    ]
