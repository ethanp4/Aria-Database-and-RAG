"""A-I2: a product image path missing from the static manifest must never 500 a page in production."""
import json
import tempfile
from pathlib import Path

from django.core.cache import cache
from django.template import Context, Template
from django.test import TestCase, override_settings
from django.urls import reverse

from products.models import Product

PRODUCTION_STORAGE = 'core.storage.ForgivingManifestStaticFilesStorage'


class ManifestStorageMixin:
    """Points staticfiles at a temporary STATIC_ROOT with a hand-written manifest (as collectstatic
    would leave it) that knows only img/photos/fins.png."""
    backend = PRODUCTION_STORAGE

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'img/photos').mkdir(parents=True)
        (root / 'img/photos/fins.abc123.png').write_bytes(b'png')
        (root / 'staticfiles.json').write_text(json.dumps(
            {'version': '1.1', 'hash': 'x', 'paths': {'img/photos/fins.png': 'img/photos/fins.abc123.png'}}))
        override = override_settings(STATIC_ROOT=str(root), STORAGES={
            'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
            'staticfiles': {'BACKEND': self.backend}})
        override.enable()
        self.addCleanup(override.disable)

    def render(self, path):
        return Template('{% load static %}{% static path %}').render(Context({'path': path}))


class StockManifestStorageTests(ManifestStorageMixin, TestCase):
    """The failure the production storage exists to prevent."""
    backend = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

    def test_stock_storage_raises_on_a_path_missing_from_the_manifest(self):
        with self.assertRaises(ValueError):
            self.render('img/photos/fins-typo.png')


class ForgivingManifestStorageTests(ManifestStorageMixin, TestCase):
    def test_known_path_is_hashed(self):
        self.assertEqual(self.render('img/photos/fins.png'), '/static/img/photos/fins.abc123.png')

    def test_unknown_path_falls_back_to_the_unhashed_url(self):
        with self.assertLogs('core.storage', 'WARNING') as logs:
            self.assertEqual(self.render('img/photos/fins-typo.png'), '/static/img/photos/fins-typo.png')
        self.assertIn('img/photos/fins-typo.png', logs.output[0])

    def test_storefront_pages_render_with_a_bad_product_image(self):
        cache.clear()
        product = Product.objects.create(sku='FIN-T', name='Typo fins', unit_price='10.00', stock_quantity=4,
                                         image='img/photos/fins-typo.png')
        for url in (reverse('products:detail', args=[product.pk]), reverse('products:browse')):
            with self.subTest(url=url), self.assertLogs('core.storage', 'WARNING'):
                r = self.client.get(url)
                self.assertEqual(r.status_code, 200)
                self.assertContains(r, '/static/img/photos/fins-typo.png')
