"""Help page (Figma H-05, node 2325:321) and the help bar on every storefront screen (2325:340).

The help bar sits under the storefront nav: a location label on the left, the Help button
(Figma component 2324:70) on the right. On /help/ the button is the current page
(aria-current="page", Current=Yes look). Staff and admin get the console nav instead, so they
see no help bar, and /help/ is a storefront page (@customer_or_guest): 403 for them.
"""
import re

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from accounts.models import ROLE_ADMIN, ROLE_CUSTOMER, ROLE_STAFF, Account

HELP = '/help/'
HELP_BTN = re.compile(r'<a\b[^>]*class="aria-helpbtn"[^>]*>')
LOCATION = re.compile(r'class="aria-helpbar__location"[^>]*>(.*?)</p>', re.S)


def make_account(username, role=ROLE_CUSTOMER):
    return Account.objects.create(username=username, password_hash='x', account_type=role)


def login(client, account):
    session = client.session
    session['account_id'] = account.account_id
    session.save()


def help_buttons(response):
    return HELP_BTN.findall(response.content.decode())


def location(response):
    match = LOCATION.search(response.content.decode())
    return ' '.join(re.sub(r'<[^>]+>', ' ', match.group(1)).split()) if match else None


class HelpPageTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_url_name(self):
        self.assertEqual(reverse('core:help'), HELP)

    def test_guest_sees_every_section(self):
        page = self.client.get(HELP)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, '<h1>Help</h1>', html=True)
        self.assertContains(page, 'Answers for sizing, gear words and orders. Help is always here, top right.')
        for heading in ('Getting started', 'Measuring for a wetsuit', 'Gear words', 'Orders and shipping'):
            self.assertContains(page, f'>{heading}</h2>')
        self.assertContains(page, 'Use a soft tape in centimetres. Height without shoes. Chest at the fullest '
                                  'part, under your arms. Waist at the narrowest point.')
        for term in ('BCD', 'Thickness (mm)', 'Semi-dry', 'Open heel'):
            self.assertContains(page, f'<dt>{term}</dt>', html=True)
        self.assertContains(page, 'Ships across Canada and the US. All prices in CAD.')

    def test_getting_started_links_to_the_fit_chat_and_people_to_contact(self):
        page = self.client.get(HELP)
        self.assertContains(page, f'href="{reverse("chat:ask")}?start=fit"')
        self.assertContains(page, 'Prefer a person?')
        self.assertContains(page, f'href="{reverse("core:contact")}"')
        self.assertContains(page, 'Talk to Aria staff')

    def test_customer_sees_the_page(self):
        login(self.client, make_account('cora'))
        page = self.client.get(HELP)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Gear words')

    def test_staff_and_admin_are_forbidden(self):
        for role in (ROLE_STAFF, ROLE_ADMIN):
            login(self.client, make_account(f'{role}-help', role))
            self.assertEqual(self.client.get(HELP).status_code, 403, role)

    def test_post_is_not_allowed(self):
        self.assertEqual(self.client.post(HELP).status_code, 405)


class HelpBarTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_help_button_is_on_every_storefront_screen_and_not_current(self):
        for name in ('core:home', 'products:browse', 'cart:detail', 'core:contact', 'orders:lookup',
                     'accounts:login', 'chat:ask'):
            page = self.client.get(reverse(name))
            self.assertEqual(page.status_code, 200, name)
            buttons = help_buttons(page)
            self.assertEqual(len(buttons), 1, name)
            self.assertIn(f'href="{HELP}"', buttons[0], name)
            self.assertNotIn('aria-current', buttons[0], name)

    def test_help_button_is_current_on_the_help_page(self):
        buttons = help_buttons(self.client.get(HELP))
        self.assertEqual(len(buttons), 1)
        self.assertIn('aria-current="page"', buttons[0])

    def test_customer_pages_have_the_help_bar(self):
        login(self.client, make_account('cora'))
        page = self.client.get(reverse('orders:history'))
        self.assertEqual(len(help_buttons(page)), 1)
        self.assertEqual(location(page), 'You are on: My orders')

    def test_location_label_names_the_screen(self):
        expect = {
            'core:home': 'Home',
            'products:browse': 'Shop',
            'cart:detail': 'Cart',
            'core:contact': 'Contact staff',
            'core:help': 'Help',
        }
        for name, label in expect.items():
            self.assertEqual(location(self.client.get(reverse(name))), f'You are on: {label}', name)

    def test_unmapped_view_has_no_location_label_but_keeps_the_button(self):
        from unittest import mock

        from core import context_processors
        with mock.patch.dict(context_processors.HELP_LOCATIONS, clear=True):
            page = self.client.get(reverse('core:home'))
        self.assertEqual(len(help_buttons(page)), 1)
        self.assertNotContains(page, 'aria-helpbar__location')
        self.assertNotContains(page, 'You are on:')

    def test_help_sections_have_no_labelledby_landmarks(self):
        self.assertNotContains(self.client.get(HELP), 'aria-labelledby="help-')

    def test_staff_and_admin_get_the_console_nav_without_a_help_bar(self):
        for role in (ROLE_STAFF, ROLE_ADMIN):
            login(self.client, make_account(f'{role}-bar', role))
            page = self.client.get(reverse('products:browse'))
            self.assertEqual(page.status_code, 200, role)
            self.assertEqual(help_buttons(page), [], role)
            self.assertNotContains(page, 'aria-helpbar')
