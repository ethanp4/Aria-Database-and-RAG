"""Theme tokens (static/css/aria.css) and the theme menu in the site shell.

The contrast checks parse the real token values for both themes, so a palette edit
that breaks WCAG 2.2 AA fails here (docs/design/theme.md lists the pairs and ratios).
"""
import re
from itertools import product
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from accounts.models import ROLE_ADMIN, ROLE_CUSTOMER, ROLE_STAFF, Account
from orders.tests.test_views import login

BASE = Path(settings.BASE_DIR)
CSS_DIR = BASE / 'static' / 'css'
ARIA_CSS = CSS_DIR / 'aria.css'
PAGE_CSS = ('storefront.css', 'checkout.css', 'backoffice.css', 'console.css', 'analytics.css', 'assistant.css')
BASE_HTML = BASE / 'templates' / 'base.html'

TEXT_AA = 4.5   # WCAG 1.4.3 normal text
UI_AA = 3.0     # WCAG 1.4.11 UI components / graphics

REQUIRED_TOKENS = {
    'bg-page', 'bg-surface', 'bg-subtle', 'bg-inverse', 'bg-inverse-raised',
    'text-primary', 'text-secondary', 'text-inverse', 'text-on-inverse-muted',
    'text-on-brand', 'text-on-accent', 'text-on-error',
    'brand-primary', 'brand-primary-hover', 'brand-subtle', 'brand-accent', 'brand-accent-hover',
    'border-default', 'border-strong', 'border-control', 'focus-ring',
    'success', 'success-bg', 'success-border', 'warning', 'warning-bg', 'warning-border',
    'error', 'error-bg', 'error-border', 'error-hover', 'info', 'info-bg', 'info-border',
    'chart-1', 'chart-2', 'chart-3', 'chart-4', 'chart-5', 'chart-6', 'chart-grid', 'chart-axis',
}
STATUSES = ('success', 'warning', 'error', 'info')
CHARTS = tuple(f'chart-{n}' for n in range(1, 7))
BACKGROUNDS = ('bg-page', 'bg-surface', 'bg-subtle')


def theme_tokens(theme):
    """{'bg-page': '#07111a', ...} from the theme's block in aria.css."""
    css = ARIA_CSS.read_text(encoding='utf-8')
    selector = r':root\[data-theme="dark"\]' if theme == 'dark' else r':root,\s*:root\[data-theme="light"\]'
    match = re.search(selector + r'\s*\{(.*?)\n\}', css, re.S)
    assert match, f'no {theme} token block in aria.css'
    return {name: value.lower() for name, value in
            re.findall(r'--color-([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})\s*;', match.group(1))}


def luminance(hex_colour):
    def channel(c):
        c = c / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(a, b):
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def required_pairs():
    """(foreground, background, minimum) the UI relies on, in both themes."""
    pairs = []
    # body text on every general background
    for fg, bg in product(('text-primary', 'text-secondary', 'brand-primary'), BACKGROUNDS):
        pairs.append((fg, bg, TEXT_AA))
    pairs += [
        ('brand-primary', 'brand-subtle', TEXT_AA),     # selected chips, source pills
        ('text-primary', 'brand-subtle', TEXT_AA),      # hovered table rows
        ('text-on-brand', 'brand-primary', TEXT_AA),    # primary button, badges, current step
        ('text-on-brand', 'brand-primary-hover', TEXT_AA),
        ('text-on-accent', 'brand-accent', TEXT_AA),    # accent (place order) button
        ('text-on-accent', 'brand-accent-hover', TEXT_AA),
        ('text-on-error', 'error', TEXT_AA),            # danger button
        ('text-on-error', 'error-hover', TEXT_AA),
        ('text-inverse', 'bg-inverse', TEXT_AA),        # footer, feature panel, table head
        ('text-inverse', 'bg-inverse-raised', TEXT_AA),
        ('text-on-inverse-muted', 'bg-inverse', TEXT_AA),
        ('text-on-inverse-muted', 'bg-inverse-raised', TEXT_AA),
        ('text-primary', 'info-bg', TEXT_AA),           # info alert body text
    ]
    for status in STATUSES:
        pairs.append((status, f'{status}-bg', TEXT_AA))         # badge / alert text
        pairs.append((status, 'bg-surface', TEXT_AA))           # field errors etc.
        pairs.append((status, 'bg-page', TEXT_AA))
        pairs.append((f'{status}-border', f'{status}-bg', UI_AA))
    for ui, bg in product(('border-control', 'focus-ring'), BACKGROUNDS):
        pairs.append((ui, bg, UI_AA))
    for series, bg in product(CHARTS, ('bg-surface', 'bg-page')):
        pairs.append((series, bg, UI_AA))
    return pairs


class ThemeTokenTests(SimpleTestCase):
    def test_both_themes_define_every_required_token(self):
        light, dark = theme_tokens('light'), theme_tokens('dark')
        self.assertFalse(REQUIRED_TOKENS - set(light), 'light theme is missing tokens')
        self.assertFalse(REQUIRED_TOKENS - set(dark), 'dark theme is missing tokens')
        self.assertEqual(set(light), set(dark), 'themes must define the same colour tokens')

    def test_dark_theme_keeps_the_figma_variables(self):
        figma = {
            'bg-page': '#07111a', 'bg-surface': '#0d1a26', 'bg-subtle': '#152638',
            'bg-inverse': '#030a10', 'bg-inverse-raised': '#0a1824',
            'text-primary': '#e8eef3', 'text-secondary': '#93a4b4', 'text-inverse': '#eef3f7',
            'text-on-inverse-muted': '#8c9dad', 'text-on-accent': '#041019',
            'brand-primary': '#5cc6ee', 'brand-accent': '#ff7a59',
            'border-default': '#1d3042', 'border-strong': '#3a5267',
        }
        dark = theme_tokens('dark')
        for name, value in figma.items():
            self.assertEqual(dark[name], value, name)

    def test_wcag_contrast_of_key_pairs(self):
        for theme in ('light', 'dark'):
            tokens = theme_tokens(theme)
            for fg, bg, minimum in required_pairs():
                ratio = contrast(tokens[fg], tokens[bg])
                with self.subTest(theme=theme, fg=fg, bg=bg):
                    self.assertGreaterEqual(
                        round(ratio, 2), minimum,
                        f'{theme}: {fg} {tokens[fg]} on {bg} {tokens[bg]} is {ratio:.2f}:1')

    def test_status_colours_are_not_interchangeable(self):
        # each status reads differently from the others even without hue: the
        # fg/bg pairs must not collapse to the same colour (labels + icons do the rest)
        for theme in ('light', 'dark'):
            tokens = theme_tokens(theme)
            fgs = {tokens[s] for s in STATUSES}
            bgs = {tokens[f'{s}-bg'] for s in STATUSES}
            self.assertEqual(len(fgs), 4, theme)
            self.assertEqual(len(bgs), 4, theme)

    def test_head_script_theme_colors_match_page_background(self):
        html = BASE_HTML.read_text(encoding='utf-8')
        match = re.search(r"THEME_COLORS = \{ light: '(#[0-9a-f]{6})', dark: '(#[0-9a-f]{6})' \}", html)
        self.assertIsNotNone(match, 'THEME_COLORS not found in base.html')
        self.assertEqual(match.group(1), theme_tokens('light')['bg-page'])
        self.assertEqual(match.group(2), theme_tokens('dark')['bg-page'])

    def test_colours_only_come_from_tokens(self):
        """Hex/rgb colours live only in aria.css's theme blocks; nothing else hardcodes one."""
        colour = re.compile(r'#[0-9a-fA-F]{3,8}\b|rgba?\(')
        css = ARIA_CSS.read_text(encoding='utf-8')
        outside_blocks = re.sub(r':root[^{]*\{\n.*?\n\}', '', css, flags=re.S)
        self.assertEqual(colour.findall(outside_blocks), [], 'aria.css outside the token blocks')
        for name in PAGE_CSS:
            text = (CSS_DIR / name).read_text(encoding='utf-8')
            self.assertEqual(colour.findall(text), [], name)

    def test_every_icon_file_is_recoloured_by_a_mask(self):
        """Icons are <img> files recoloured with a CSS mask; a file without its mask line keeps
        the Figma stroke colour and breaks the light theme."""
        css = ARIA_CSS.read_text(encoding='utf-8')
        missing = [icon.name for icon in sorted((BASE / 'static' / 'img' / 'icons').glob('*.svg'))
                   if f'mask-image: url("../img/icons/{icon.name}")' not in css]
        self.assertEqual(missing, [])

    def test_no_text_below_the_caption_size(self):
        # C-M6: 12 and 13 px captions moved to --text-caption (14px); nothing smaller remains
        offenders = []
        for path in CSS_DIR.glob('*.css'):
            for match in re.finditer(r'font-size:\s*(\d+(?:\.\d+)?)px', path.read_text(encoding='utf-8')):
                if float(match.group(1)) < 14:
                    offenders.append(f'{path.name}: {match.group(0)}')
        charts = (BASE / 'static' / 'js' / 'charts.js').read_text(encoding='utf-8')
        offenders += [f'charts.js: {m.group(0)}' for m in re.finditer(r'font: \{[^}]*size: (\d+)', charts)
                      if int(m.group(1)) < 14]
        self.assertEqual(offenders, [])

    def test_hero_motion_stops_by_itself(self):
        """WCAG 2.2.2 (C-M11): the decorative hero shafts and particles play a few loops and
        then rest on a static frame instead of moving forever next to the page content."""
        css = (CSS_DIR / 'storefront.css').read_text(encoding='utf-8')
        for selector in ('.sf-shaft', '.sf-particle'):
            rule = re.search(re.escape(selector) + r' \{([^}]*)\}', css).group(1)
            with self.subTest(selector):
                self.assertNotIn('infinite', rule)
                count = re.search(r'(?:animation-iteration-count:\s*|\d+s [\w-]+ )(\d+)', rule)
                self.assertTrue(count and 1 <= int(count.group(1)) <= 3, rule)
                self.assertRegex(rule, r'forwards|both')

    def test_console_toast_clears_the_ask_aria_button_on_narrow_screens(self):
        """C-M14: below 1000 px the centred toast would sit over the bottom-right Ask Aria button;
        it rises above the button instead."""
        css = (CSS_DIR / 'console.css').read_text(encoding='utf-8')
        block = re.search(r'@media \(max-width: 999\.98px\) \{\s*body:has\(> \.ask-aria-fab\) \.console-toast '
                          r'\{ bottom: calc\(([^)]*)\); \}', css)
        self.assertIsNotNone(block)
        self.assertIn('52px', block.group(1))     # the button's height

    def test_staff_table_references_never_wrap(self):
        """RF-/AR- references in console tables carry .ref-nowrap (console.css), so they
        don't break at the hyphen on narrow screens (T19)."""
        link = re.compile(r'<a\b([^>]*)>\{\{ [\w.]*reference \}\}</a>')
        offenders, checked = [], 0
        for path in BASE.glob('**/templates/**/*.html'):
            source = path.read_text(encoding='utf-8')
            if path.name == '_refund_rows.html':     # rows included into a console table
                tables = source
            else:
                tables = ''.join(re.findall(r'<table class="console-table.*?</table>', source, re.S))
            for m in link.finditer(tables):
                if ':staff_detail' not in m.group(1):
                    continue
                checked += 1
                if 'ref-nowrap' not in m.group(1):
                    offenders.append(f'{path.relative_to(BASE)}: {m.group(0)[:70]}')
        self.assertGreaterEqual(checked, 10)
        self.assertEqual(offenders, [])

    def test_templates_have_no_hardcoded_colours(self):
        attr = re.compile(r'(?:stroke|fill|color|background)\s*[=:]\s*"?\s*#[0-9a-fA-F]{3,6}\b')
        offenders = []
        for path in BASE.glob('**/templates/**/*.html'):
            if attr.search(path.read_text(encoding='utf-8')):
                offenders.append(str(path.relative_to(BASE)))
        self.assertEqual(offenders, [])


class ThemeMenuTests(TestCase):
    def assert_theme_menu(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-theme-trigger')
        self.assertContains(response, 'aria-label="Colour theme: Auto"')
        for choice in ('auto', 'light', 'dark'):
            self.assertContains(response, f'data-theme-choice="{choice}"')
        self.assertContains(response, 'role="status" aria-live="polite" data-theme-status')
        self.assertContains(response, 'js/theme.js')
        self.assertContains(response, "window.AriaTheme")
        self.assertNotContains(response, 'Theme before first paint')  # template comment must not leak

    def test_guest_sees_theme_menu(self):
        self.assert_theme_menu(self.client.get(reverse('products:browse')))

    def test_every_role_sees_theme_menu(self):
        pages = {ROLE_CUSTOMER: 'products:browse', ROLE_STAFF: 'orders:staff_list',
                 ROLE_ADMIN: 'products:dashboard'}
        for role, page in pages.items():
            with self.subTest(role=role):
                self.client.logout()
                login(self.client, Account.objects.create(
                    username=f'theme-{role}', password_hash='x', account_type=role))
                self.assert_theme_menu(self.client.get(reverse(page)))

    def test_theme_script_survives_blocked_storage(self):
        # C-M8 (no JS runner here: pin the source). The OS listener is attached before any
        # storage access and reads the in-memory choice, so a blocked localStorage neither
        # stops "auto" from following the OS nor lets the OS override an explicit choice
        source = (BASE / 'static' / 'js' / 'theme.js').read_text(encoding='utf-8')
        attach = source.index("addEventListener('change', onSystemChange)")
        self.assertLess(attach, source.index('window.localStorage'))
        self.assertLess(attach, source.index("document.addEventListener('DOMContentLoaded'"))
        self.assertIn("function onSystemChange() { if (current() === 'auto')", source)
        self.assertIn('function current() { return chosen || T.read(); }', source)
        self.assertRegex(source, r'function save\(pref\) \{\s+chosen = pref;')
        self.assertNotIn('T.read() ===', source)

    def test_theme_script_runs_before_stylesheets(self):
        html = BASE_HTML.read_text(encoding='utf-8')
        self.assertLess(html.index('window.AriaTheme'), html.index("{% static 'css/aria.css' %}"))
