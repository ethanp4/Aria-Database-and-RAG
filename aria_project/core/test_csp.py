"""M2: Content-Security-Policy header, and pages that need no inline script or style beyond the nonce."""
import re
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from django.views import defaults

from core.templatetags.aria_ui import segment_class, width_class
from products.models import Product

INLINE_SCRIPT = re.compile(r'<script(?![^>]*\bsrc=)(?![^>]*type="application/json")([^>]*)>', re.I)
TEMPLATES = [p for p in Path(settings.BASE_DIR).rglob('*.html') if 'staticfiles' not in p.parts]


def directives(response):
    header = response.headers['Content-Security-Policy']
    return {part.split()[0]: part.split()[1:] for part in header.split('; ')}


class CspHeaderTests(TestCase):
    def setUp(self):
        Product.objects.create(sku='MASK-1', name='Mask', unit_price=Decimal('50.00'), stock_quantity=3)

    def test_header_is_strict(self):
        policy = directives(self.client.get(reverse('core:home')))
        self.assertEqual(policy['default-src'], ["'self'"])
        self.assertEqual(policy['object-src'], ["'none'"])
        self.assertEqual(policy['frame-ancestors'], ["'none'"])
        self.assertEqual(policy['base-uri'], ["'self'"])
        self.assertEqual(policy['form-action'], ["'self'"])
        self.assertEqual(policy['connect-src'], ["'self'"])
        self.assertEqual(policy['img-src'], ["'self'", 'data:'])
        self.assertIn('https://fonts.gstatic.com', policy['font-src'])
        self.assertIn('https://fonts.googleapis.com', policy['style-src'])
        # Plotly can't inject its <style> under this policy, so its stylesheet is allowed instead
        self.assertIn('https://cdn.jsdelivr.net/npm/plotly.js@3.7.0/dist/', policy['style-src'])
        for directive in ('script-src', 'style-src'):
            self.assertNotIn("'unsafe-inline'", policy[directive])
            self.assertNotIn("'unsafe-eval'", policy[directive])
        # third-party scripts only from the pinned CDN paths, never a whole host
        self.assertNotIn('https://cdn.jsdelivr.net', policy['script-src'])
        self.assertIn('https://cdn.jsdelivr.net/npm/plotly.js-basic-dist-min@3.7.0/', policy['script-src'])

    def test_every_inline_script_carries_this_responses_nonce(self):
        product = Product.objects.get()
        self.client.post(reverse('cart:add', args=[product.pk]), {'quantity': 1})
        for url in (reverse('core:home'), reverse('products:detail', args=[product.pk]),
                    reverse('cart:checkout'), reverse('accounts:login'), '/no-such-page/'):
            with self.subTest(url=url):
                response = self.client.get(url)
                nonce = re.search(r"'nonce-([^']+)'", response.headers['Content-Security-Policy']).group(1)
                inline = INLINE_SCRIPT.findall(response.content.decode())
                self.assertTrue(inline, 'the head theme script is inline')
                for attrs in inline:
                    self.assertIn(f'nonce="{nonce}"', attrs)

    def test_500_page_has_no_inline_script(self):
        body = defaults.server_error(RequestFactory().get('/')).content.decode()
        self.assertEqual(INLINE_SCRIPT.findall(body), [])
        self.assertIn('/static/js/error-theme.js', body)


class NoInlineCodeInTemplatesTests(SimpleTestCase):
    def test_no_inline_styles_handlers_or_unnonced_scripts(self):
        for path in TEMPLATES:
            html = path.read_text(encoding='utf-8')
            with self.subTest(template=str(path.relative_to(settings.BASE_DIR))):
                self.assertNotRegex(html, r'\sstyle="', 'use a class (CSP: no inline styles)')
                self.assertNotRegex(html, r'<style', 'use a stylesheet (CSP: no inline styles)')
                self.assertNotRegex(html, r'\son[a-z]+="', 'use addEventListener in a static file')
                self.assertNotRegex(html, r'href="javascript:')
                for attrs in INLINE_SCRIPT.findall(html):
                    self.assertIn('nonce="{{ csp_nonce }}"', attrs)

    def test_width_class(self):
        self.assertEqual(width_class(42.4), 'u-w-42')
        self.assertEqual(width_class('99.6'), 'u-w-100')
        self.assertEqual(width_class(Decimal('7.5')), 'u-w-8')
        self.assertEqual(width_class(None), 'u-w-0')
        self.assertEqual(width_class(140), 'u-w-100')
        self.assertEqual(width_class(-3), 'u-w-0')

    def test_segment_class_never_sums_above_100(self):
        for parts in ([100 / 3] * 3, [33.5, 33.5, 33], [12.5] * 8, [0.5] * 200, [99.9, 0.1]):
            total = sum(int(segment_class(p).removeprefix('u-w-')) for p in parts)
            self.assertLessEqual(total, 100, parts)
        self.assertEqual(segment_class(42.9), 'u-w-42')
        self.assertEqual(segment_class(None), 'u-w-0')
        self.assertEqual(segment_class(140), 'u-w-100')
        self.assertEqual(segment_class(-3), 'u-w-0')
