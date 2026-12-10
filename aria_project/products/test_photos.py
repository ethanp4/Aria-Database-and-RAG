"""Every product gets a fitting photo (products/photos.py): the seed catalogues, the
fill_product_images command for already-seeded databases, and the cart/checkout fallback."""
import re
from decimal import Decimal
from io import StringIO

from django.contrib.staticfiles import finders
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from core.seed import catalogue
from products.models import Category, InventoryMovement, Product
from products.photos import ALL_PHOTOS, DEFAULT_PHOTO, display_photo, photo_for

SAMPLE_PASSWORDS = {'password': 'Reef-Lantern-2048', 'staff_password': 'Kelp-Harbour-7731'}


class PhotoMappingTests(SimpleTestCase):
    def test_every_mapped_photo_is_a_static_file_collectstatic_will_pick_up(self):
        for photo in ALL_PHOTOS:
            with self.subTest(photo=photo):
                self.assertIsNotNone(finders.find(photo), f'{photo} is not in static/')

    def test_every_seed_business_product_maps_to_a_photo(self):
        for d in catalogue.products():
            with self.subTest(sku=d.sku):
                photo = photo_for(d.category, d.name, d.attributes)
                self.assertTrue(photo)
                self.assertIsNotNone(finders.find(photo))

    def test_seed_business_types_get_their_own_photo(self):
        photos = {d.sku: photo_for(d.category, d.name, d.attributes) for d in catalogue.products()}
        expected = {
            'GL3-NEO-M': 'img/photos/gloves.jpg', 'HD5-NEO-M': 'img/photos/hood.jpg',
            'BT5-ROC-M': 'img/photos/boots.jpg', 'BT3-SFT-L': 'img/photos/boots.jpg',
            'FN-PDL-M': 'img/photos/fins.png', 'WS5-CST-M': 'img/photos/wetsuit.jpg',
            'BCD-WNG': 'img/photos/bcd.jpg', 'BCD-REEF-M': 'img/photos/bcd.jpg',
            'REG-D1S': 'img/photos/regulator.jpg', 'GAU-SPG': 'img/photos/regulator.jpg',
            'ACC-SMB': 'img/photos/accessories.jpg', 'ACC-STR': 'img/photos/accessories.jpg',
            'LGT-BK3': 'img/photos/dive-light.jpg', 'MSK-LV1': 'img/photos/mask-snorkel.png',
        }
        for sku, photo in expected.items():
            with self.subTest(sku=sku):
                self.assertEqual(photos[sku], photo)

    def test_whole_words_only(self):
        self.assertEqual(photo_for('Buoyancy & Exposure', '5 mm hooded wetsuit'), 'img/photos/wetsuit.jpg')
        self.assertEqual(photo_for('Masks & Snorkels', 'Lightweight Low-volume dive mask'),
                         'img/photos/mask-snorkel.png')
        self.assertEqual(photo_for('Kites', 'Power kite'), '')

    def test_seed_categories_use_the_shared_photos(self):
        for name, _, photo in catalogue.CATEGORIES:
            with self.subTest(category=name):
                self.assertTrue(photo)
                self.assertIsNotNone(finders.find(photo))


class SampleDataPhotoTests(TestCase):
    def test_every_sample_product_has_a_fitting_photo(self):
        call_command('create_sample_data', verbosity=0, **SAMPLE_PASSWORDS)
        self.assertFalse(Product.objects.filter(image='').exists())
        for image in set(Product.objects.values_list('image', flat=True)):
            with self.subTest(image=image):
                self.assertIsNotNone(finders.find(image))
        images = dict(Product.objects.values_list('sku', 'image'))
        expected = {
            'GLOVE-001': 'img/photos/gloves.jpg', 'GEN-HOOD-01': 'img/photos/hood.jpg',
            'BOOT-001': 'img/photos/boots.jpg', 'GEN-BOOT-03': 'img/photos/boots.jpg',
            'SUIT-002': 'img/photos/wetsuit.jpg', 'BCD-001': 'img/photos/bcd.jpg',
            'BCD-REEF-M': 'img/photos/bcd.jpg', 'REG-001': 'img/photos/regulator.jpg',
            'SMB-001': 'img/photos/accessories.jpg', 'LIGHT-001': 'img/photos/dive-light.jpg',
            'COMP-004': 'img/photos/dive-computer.png',
        }
        for sku, photo in expected.items():
            with self.subTest(sku=sku):
                self.assertEqual(images[sku], photo)


class FillProductImagesTests(TestCase):
    def setUp(self):
        self.cats = {name: Category.objects.create(name=name) for name in
                     ('BCDs', 'Wetsuits & Exposure', 'Fins & Boots', 'Kites')}

    def product(self, sku, name, category, image='', **attributes):
        return Product.objects.create(sku=sku, name=name, category=self.cats[category], unit_price=Decimal('10.00'),
                                      stock_quantity=4, image=image, attributes=attributes)

    def run_command(self, *args):
        out = StringIO()
        call_command('fill_product_images', *args, stdout=out)
        return out.getvalue()

    def image(self, product):
        product.refresh_from_db()
        return product.image

    def test_dry_run_then_apply_then_idempotent(self):
        bcd = self.product('BCD-1', 'Travel BCD', 'BCDs')
        gloves = self.product('GL-M', 'Grip 3 mm dive gloves — M', 'Wetsuits & Exposure',
                              image='img/photos/wetsuit.jpg', family='grip-3mm-gloves', size='M')
        boots = self.product('BT-M', 'Rockpool 5 mm dive boots — M', 'Fins & Boots',
                             image='img/photos/fins.png', family='rockpool-5mm-boots', size='M')
        suit = self.product('WS-M', 'Reef 3 mm wetsuit — M', 'Wetsuits & Exposure', image='img/photos/wetsuit.jpg')
        custom = self.product('BT-X', 'Studio boots', 'Fins & Boots', image='img/products/studio-boots.jpg')
        kite = self.product('KT-1', 'Power kite', 'Kites')
        stock_before = dict(Product.objects.values_list('sku', 'stock_quantity'))

        out = self.run_command()
        self.assertIn('Would update 3 products; 1 already fine; 1 kept (custom photo); 1 unmapped.', out)
        self.assertIn('Would update GL-M: img/photos/wetsuit.jpg -> img/photos/gloves.jpg', out)
        self.assertIn('No photo maps to KT-1', out)
        self.assertEqual(self.image(bcd), '')  # dry run wrote nothing
        self.assertEqual(self.image(gloves), 'img/photos/wetsuit.jpg')

        out = self.run_command('--apply')
        self.assertIn('Updated 3 products', out)
        self.assertEqual(self.image(bcd), 'img/photos/bcd.jpg')
        self.assertEqual(self.image(gloves), 'img/photos/gloves.jpg')
        self.assertEqual(self.image(boots), 'img/photos/boots.jpg')
        self.assertEqual(self.image(suit), 'img/photos/wetsuit.jpg')
        self.assertEqual(self.image(custom), 'img/products/studio-boots.jpg')  # an admin's choice stays
        self.assertEqual(self.image(kite), '')
        # only the image column: stock untouched, no inventory movements
        self.assertEqual(dict(Product.objects.values_list('sku', 'stock_quantity')), stock_before)
        self.assertFalse(InventoryMovement.objects.exists())

        out = self.run_command('--apply')
        self.assertIn('Updated 0 products; 4 already fine; 1 kept (custom photo); 1 unmapped.', out)

    def test_a_category_photo_borrowed_from_another_category_is_kept(self):
        # fins.png on a BCD is not the BCD category's shared photo: someone chose it, keep it
        bcd = self.product('BCD-2', 'Wing BCD', 'BCDs', image='img/photos/fins.png')
        self.run_command('--apply')
        self.assertEqual(self.image(bcd), 'img/photos/fins.png')


class CartPhotoFallbackTests(TestCase):
    IMG = re.compile(r'<img class="(?:sf-thumb sf-thumb--photo|checkout-line__thumb)" src="([^"]+)" alt=""')

    def setUp(self):
        bcds = Category.objects.create(name='BCDs')
        self.bcd = Product.objects.create(sku='BCD-9', name='Travel BCD', category=bcds,
                                          unit_price=Decimal('50.00'), stock_quantity=5, image='')
        self.client.post(reverse('cart:add', args=[self.bcd.pk]), {'quantity': 1})

    def test_cart_and_checkout_show_the_mapped_photo_for_a_product_without_one(self):
        for url in (reverse('cart:detail'), reverse('cart:checkout')):
            with self.subTest(url=url):
                r = self.client.get(url)
                self.assertEqual(r.status_code, 200)
                html = r.content.decode()
                self.assertEqual(self.IMG.findall(html), ['/static/img/photos/bcd.jpg'])
                self.assertNotIn('No photo', html)

    def test_unmapped_product_gets_the_default_photo(self):
        Product.objects.filter(pk=self.bcd.pk).update(name='Mystery item', category=None)
        r = self.client.get(reverse('cart:detail'))
        self.assertEqual(self.IMG.findall(r.content.decode()), [f'/static/{DEFAULT_PHOTO}'])

    def test_own_photo_wins(self):
        self.bcd.image = 'img/photos/fins.png'
        self.assertEqual(display_photo(self.bcd), 'img/photos/fins.png')
