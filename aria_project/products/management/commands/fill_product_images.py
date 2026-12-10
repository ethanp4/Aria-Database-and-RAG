"""Give every product a fitting photo on a database seeded before the per-type photos existed
(BCDs, regulators and accessories had none; gloves and hoods showed the wetsuit photo, boots the
fins photo).

    python manage.py fill_product_images            # dry run: prints what would change, writes nothing
    python manage.py fill_product_images --apply    # writes, in one transaction

The photo comes from products/photos.py (the same mapping seed_business and create_sample_data
use). A product is changed only when its image is empty or is just the shared photo of its category
(a borrowed stand-in); any other path was chosen by an admin and is kept. Running it twice changes
nothing the second time.

Only products.image is written: no stock, price or other column changes, so no InventoryMovement
is needed (updated_at is left as it is). Categories have no photo column (the storefront takes a
category's photo from its first photographed product, products/display.py), so they pick up the new
photos from their products.
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from products.models import Product
from products.photos import is_replaceable, product_photo_for

BATCH = 500


class Command(BaseCommand):
    help = 'Fill empty or borrowed product photos from products/photos.py (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write the changes (default: dry run).')

    def handle(self, *args, apply=False, **options):
        if apply:
            with transaction.atomic():
                changes, counts = self._plan(lock=True)
                for start in range(0, len(changes), BATCH):
                    Product.objects.bulk_update([p for p, _ in changes[start:start + BATCH]], ['image'])
        else:
            changes, counts = self._plan(lock=False)

        verb = 'Updated' if apply else 'Would update'
        for product, old in changes:
            self.stdout.write(f'{verb} {product.sku}: {old or "(empty)"} -> {product.image}')
        for product in counts['unmapped']:
            self.stdout.write(self.style.WARNING(
                f'No photo maps to {product.sku} ({product.name}); set one on the product edit page.'))
        self.stdout.write(
            f'{verb} {len(changes)} products; {counts["ok"]} already fine; '
            f'{counts["custom"]} kept (custom photo); {len(counts["unmapped"])} unmapped.')
        if not apply and changes:
            self.stdout.write('Dry run: nothing written. Run again with --apply to save.')

    # [(product with the new image set, old image)], counts; with lock=True the rows are locked
    def _plan(self, lock):
        rows = (Product.objects.select_related('category').order_by('product_id')
                .only('product_id', 'sku', 'name', 'image', 'attributes', 'category__name'))
        if lock:
            rows = rows.select_for_update(of=('self',))
        changes, counts = [], {'ok': 0, 'custom': 0, 'unmapped': []}
        for product in rows:
            target = product_photo_for(product)
            if product.image and product.image == target:
                counts['ok'] += 1
            elif not is_replaceable(product):
                counts['custom'] += 1
            elif not target:
                counts['unmapped'].append(product)
            else:
                old, product.image = product.image, target
                changes.append((product, old))
        return changes, counts
