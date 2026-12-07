"""Landing page, contact-staff form (SupportMessage) and the cache rate limiter."""
import uuid
from decimal import Decimal

from django.contrib.sessions.backends.db import SessionStore
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from accounts.models import ROLE_ADMIN, ROLE_CUSTOMER, ROLE_STAFF, Account, Profile
from orders.tests.test_models import make_order
from products.models import Category, Product

from . import ratelimit
from .forms import parse_order_reference
from .models import SupportMessage
from .views import MSG_RATE_LIMITED

CONTACT = reverse('core:contact')
SENT = reverse('core:contact_sent')


def make_account(username, role=ROLE_CUSTOMER):
    return Account.objects.create(username=username, password_hash='x', account_type=role)


def login(client, account):
    session = client.session
    session['account_id'] = account.account_id
    session.save()


def contact_data(**over):
    data = {'name': 'Gina Guest', 'email': 'gina@example.com', 'order_reference': '',
            'subject': 'sizing', 'body': 'Which fin size for a 9 boot?',
            'submission_key': str(uuid.uuid4())}
    data.update(over)
    return data


class HomeTests(TestCase):
    def setUp(self):
        cache.clear()  # popular-product ids are cached

    def test_landing_shows_hero_categories_with_photos_and_popular(self):
        fins = Category.objects.create(name='Fins')
        Category.objects.create(name='Lights')
        Product.objects.create(sku='FIN-1', name='Open heel fins', category=fins, unit_price=Decimal('99.00'),
                               stock_quantity=3, image='img/photos/fins.png', cost=Decimal('41.00'))
        r = self.client.get(reverse('core:home'))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Gear for the<br>deep end')
        self.assertContains(r, 'img/photos/reef-hero.jpg')
        self.assertContains(r, 'Fins')
        self.assertContains(r, 'Lights')
        self.assertContains(r, '/static/img/photos/fins.png')
        self.assertContains(r, 'Open heel fins')
        # cost is admin-only
        self.assertNotContains(r, '41.00')

    def test_categories_follow_display_order_and_nav_uses_short_labels(self):
        Category.objects.create(name='Dive Computers & Instruments', nav_label='Dive computers', position=2)
        Category.objects.create(name='Masks & Snorkels', nav_label='Masks & snorkels', position=1)
        Category.objects.create(name='Accessories & Safety', position=3)  # no label: the full name
        html = self.client.get(reverse('core:home')).content.decode()
        nav = html[html.index('aria-topnav__links'):html.index('aria-topnav__utility')]
        self.assertIn('>Dive computers<', nav)
        self.assertNotIn('>Dive Computers &amp; Instruments<', nav)
        self.assertIn('>Accessories &amp; Safety<', nav)
        self.assertLess(nav.index('Masks &amp; snorkels'), nav.index('Dive computers'))
        grid = html[html.index('sf-category-grid'):]
        self.assertLess(grid.index('Masks &amp; snorkels'), grid.index('Dive computers'))
        self.assertLess(grid.index('Dive computers'), grid.index('Accessories &amp; Safety'))

    def test_every_category_and_popular_card_shows_a_photo_never_a_text_placeholder(self):
        bcds = Category.objects.create(name='BCDs')
        fins = Category.objects.create(name='Fins')
        Product.objects.create(sku='FIN-1', name='Open heel fins', category=fins, unit_price=Decimal('99.00'),
                               stock_quantity=3, image='img/photos/fins.png')
        # no photo of its own: uses its category's photo
        straps = Product.objects.create(sku='FIN-2', name='Fin straps', category=fins, unit_price=Decimal('19.00'),
                                        stock_quantity=3)
        # a category with no photographed product at all still gets a real photo
        bcd = Product.objects.create(sku='BCD-1', name='Travel BCD', category=bcds, unit_price=Decimal('399.00'),
                                     stock_quantity=3)
        # best sellers this week, so the unphotographed products are in Popular
        from orders.models import OrderItem
        from orders.tests.test_views import confirm
        order = confirm(make_order())
        for product in (straps, bcd):
            OrderItem.objects.create(order=order, product=product, quantity=5, unit_price='10.00',
                                     line_total='50.00')
        r = self.client.get(reverse('core:home'))
        self.assertContains(r, 'Fin straps')
        self.assertContains(r, 'Travel BCD')
        self.assertNotContains(r, 'sf-photo-label')
        self.assertNotContains(r, 'photo--placeholder')
        html = r.content.decode()
        def item(marker):  # the <li> holding marker
            start = html[:html.index(marker)].rindex('<li')
            return html[start:html.index('</li>', start)]
        self.assertIn('/static/img/photos/fins.png', item('Fin straps'))
        # no photographed BCD at all: the BCD tile and the BCD card both use the reef photo
        self.assertIn('/static/img/photos/reef-hero.jpg', item('sf-category__label">BCDs'))
        self.assertIn('/static/img/photos/reef-hero.jpg', item('Travel BCD'))

    def test_popular_card_adds_to_cart_with_csrf_and_sized_products_link_to_the_product(self):
        masks = Category.objects.create(name='Masks', nav_label='Masks')
        mask = Product.objects.create(sku='MASK-1', name='Coast mask', category=masks, unit_price=Decimal('89.95'),
                                      stock_quantity=4, image='img/photos/mask-snorkel.png',
                                      attributes={'lens': 'single', 'skirt': 'clear silicone'})
        fins = Category.objects.create(name='Fins')
        sized = Product.objects.create(sku='FIN-M', name='Paddle fins — M', category=fins, unit_price='189.00',
                                       stock_quantity=4, image='img/photos/fins.png',
                                       size_chart=[{'size': 'M'}], attributes={'family': 'paddle', 'size': 'M'})
        lights = Category.objects.create(name='Lights')
        gone = Product.objects.create(sku='LIGHT-0', name='Sold-out torch', category=lights, unit_price='50.00',
                                      stock_quantity=0, image='img/photos/dive-light.jpg')
        client = self.client_class(enforce_csrf_checks=True)
        html = client.get(reverse('core:home')).content.decode()
        add_url = reverse('cart:add', args=[mask.pk])
        self.assertIn(f'action="{add_url}"', html)
        form = html[html.index(f'action="{add_url}"'):]
        form = form[:form.index('</form>')]
        self.assertIn('csrfmiddlewaretoken', form)
        self.assertIn('name="next" value="/"', form)
        self.assertIn('Add to cart', form)
        self.assertIn('Single lens · Clear silicone skirt', html)
        self.assertNotIn(f'action="{reverse("cart:add", args=[sized.pk])}"', html)
        self.assertIn(f'href="{reverse("products:detail", args=[sized.pk])}"', html)
        self.assertIn('Choose size', html)
        self.assertIn('Size M', html)
        self.assertNotIn(f'action="{reverse("cart:add", args=[gone.pk])}"', html)
        self.assertIn('Out of stock', html)

    def test_staff_get_no_add_to_cart_button(self):
        cat = Category.objects.create(name='Masks')
        Product.objects.create(sku='MASK-1', name='Coast mask', category=cat, unit_price='89.95',
                               stock_quantity=4, image='img/photos/mask-snorkel.png')
        login(self.client, make_account('stan', ROLE_STAFF))
        r = self.client.get(reverse('core:home'))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Coast mask')
        self.assertNotContains(r, 'Add to cart')

    def test_ask_aria_sits_in_the_hero_instead_of_floating_over_the_footer(self):
        r = self.client.get(reverse('core:home'))
        self.assertContains(r, 'sf-landing-hero__ask')
        self.assertNotContains(r, 'ask-aria-fab')
        # honest wording: Aria makes no certification claim about its staff
        self.assertContains(r, 'Dive staff answer your questions')


class ContactTests(TestCase):
    def setUp(self):
        cache.clear()
        self.alice = make_account('alice')
        Profile.objects.create(account=self.alice, first_name='Alice', last_name='Diver',
                               email='alice@example.com')

    def test_guest_sends_a_message_and_sees_the_sent_state(self):
        page = self.client.get(CONTACT)
        self.assertContains(page, 'Talk to our dive staff')
        self.assertContains(page, 'name="submission_key"')
        r = self.client.post(CONTACT, contact_data())
        self.assertRedirects(r, SENT)
        message = SupportMessage.objects.get()
        self.assertIsNone(message.account)
        self.assertEqual(message.status, SupportMessage.Status.NEW)
        sent = self.client.get(SENT)
        self.assertContains(sent, 'Message sent')
        self.assertContains(sent, message.reference)

    def test_customer_form_is_prefilled_and_linked_to_the_account(self):
        login(self.client, self.alice)
        page = self.client.get(CONTACT)
        self.assertContains(page, 'value="Alice Diver"')
        self.assertContains(page, 'value="alice@example.com"')
        self.client.post(CONTACT, contact_data(name='Alice Diver', email='alice@example.com'))
        self.assertEqual(SupportMessage.objects.get().account, self.alice)

    def test_same_submission_key_creates_one_message(self):
        data = contact_data()
        first = self.client.post(CONTACT, data)
        second = self.client.post(CONTACT, data)
        self.assertEqual(SupportMessage.objects.count(), 1)
        self.assertRedirects(first, SENT)
        self.assertRedirects(second, SENT)

    def test_another_senders_key_is_404(self):
        data = contact_data()
        self.client.post(CONTACT, data)
        login(self.client, self.alice)
        self.assertEqual(self.client.post(CONTACT, data).status_code, 404)
        self.assertEqual(SupportMessage.objects.count(), 1)

    def test_order_is_linked_only_when_it_belongs_to_the_sender(self):
        own = make_order(account=self.alice)
        bobs = make_order(account=make_account('bob'))
        guest = make_order(contact_email='gina@example.com')
        login(self.client, self.alice)
        self.client.post(CONTACT, contact_data(order_reference=own.reference))
        self.client.post(CONTACT, contact_data(order_reference=f'AR-{bobs.pk}'))
        self.client.logout()
        self.client.post(CONTACT, contact_data(order_reference=str(guest.pk)))
        self.client.post(CONTACT, contact_data(order_reference=str(guest.pk), email='other@example.com'))
        linked = list(SupportMessage.objects.order_by('message_id').values_list('order_id', flat=True))
        self.assertEqual(linked, [own.pk, None, guest.pk, None])
        # the typed text is still kept for staff
        self.assertEqual(SupportMessage.objects.order_by('message_id')[1].order_reference, f'AR-{bobs.pk}')

    def test_invalid_input_is_rejected(self):
        cases = {
            'empty body': {'body': '   '},
            'bad email': {'email': 'not-an-email'},
            'bad order number': {'order_reference': 'ZZ-12'},
            'missing key': {'submission_key': ''},
            'bad topic': {'subject': 'refund-now'},
        }
        for label, over in cases.items():
            with self.subTest(label):
                r = self.client.post(CONTACT, contact_data(**over))
                self.assertEqual(r.status_code, 200)
        self.assertFalse(SupportMessage.objects.exists())

    @override_settings(ARIA_RATE_LIMITS={'contact_guest': (5, 3600), 'contact': (2, 3600)})
    def test_signed_in_senders_are_rate_limited_per_account(self):
        # L3: a new session or IP does not reset a signed-in sender's count
        for ip in ('10.0.0.1', '10.0.0.2'):
            login(self.client, self.alice)
            self.assertEqual(self.client.post(CONTACT, contact_data(), REMOTE_ADDR=ip).status_code, 302)
            self.client.logout()
        login(self.client, self.alice)
        r = self.client.post(CONTACT, contact_data(), REMOTE_ADDR='10.0.0.3')
        self.assertEqual(r.status_code, 429)
        self.assertEqual(SupportMessage.objects.count(), 2)

    @override_settings(ARIA_RATE_LIMITS={'contact_guest': (2, 3600)})
    def test_guests_are_rate_limited_customers_are_not(self):
        for _ in range(2):
            self.assertEqual(self.client.post(CONTACT, contact_data()).status_code, 302)
        r = self.client.post(CONTACT, contact_data())
        self.assertEqual(r.status_code, 429)
        self.assertContains(r, MSG_RATE_LIMITED.replace("'", '&#x27;'), status_code=429)
        self.assertEqual(SupportMessage.objects.count(), 2)
        login(self.client, self.alice)
        self.assertEqual(self.client.post(CONTACT, contact_data()).status_code, 302)

    def test_staff_and_admin_get_403(self):
        for role in (ROLE_STAFF, ROLE_ADMIN):
            with self.subTest(role=role):
                login(self.client, make_account(f'u_{role}', role))
                self.assertEqual(self.client.get(CONTACT).status_code, 403)
                self.assertEqual(self.client.post(CONTACT, contact_data()).status_code, 403)
                self.assertEqual(self.client.get(SENT).status_code, 403)

    def test_sent_page_without_a_message_redirects_and_never_shows_someone_elses(self):
        self.assertRedirects(self.client.get(SENT), CONTACT)
        self.client.post(CONTACT, contact_data())
        message = SupportMessage.objects.get()
        login(self.client, self.alice)
        session = self.client.session
        session['support_sent'] = message.pk
        session.save()
        self.assertRedirects(self.client.get(SENT), CONTACT)


class OrderReferenceParsingTests(TestCase):
    def test_accepts_reference_forms(self):
        for value, expected in {'AR-000123': 123, 'ar 123': 123, '123': 123, ' AR123 ': 123,
                                'AR-0': None, 'XX-1': None, '': None, '1 OR 1=1': None,
                                '-5': None}.items():
            with self.subTest(value=value):
                self.assertEqual(parse_order_reference(value), expected)


class RateLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()

    def request(self, ip='10.0.0.1'):
        request = self.factory.post('/', REMOTE_ADDR=ip)
        request.session = self.client.session
        return request

    @override_settings(ARIA_RATE_LIMITS={'orders_lookup': (3, 900)})
    def test_counts_per_client_and_blocks_over_the_limit(self):
        results = [ratelimit.hit(self.request(), 'orders_lookup') for _ in range(4)]
        self.assertEqual(results, [True, True, True, False])
        self.assertTrue(ratelimit.is_limited(self.request(), 'orders_lookup'))
        # scopes are independent
        self.assertFalse(ratelimit.is_limited(self.request(), 'contact_guest'))


class ClientIpTests(TestCase):
    """X-Forwarded-For is client controlled: read it only behind a configured trusted proxy."""

    def ip(self, remote='203.0.113.9', xff=None):
        extra = {'REMOTE_ADDR': remote}
        if xff is not None:
            extra['HTTP_X_FORWARDED_FOR'] = xff
        return ratelimit.client_ip(RequestFactory().get('/', **extra))

    def test_default_ignores_forwarded_for(self):
        self.assertEqual(self.ip(xff='198.51.100.7'), '203.0.113.9')

    @override_settings(ARIA_TRUSTED_PROXY_HOPS=1, ARIA_TRUSTED_PROXY_CIDRS=[])
    def test_one_trusted_hop_uses_the_address_the_proxy_appended(self):
        # a client can prepend fake entries; only the rightmost (added by our proxy) counts
        self.assertEqual(self.ip(xff='1.1.1.1, 198.51.100.7'), '198.51.100.7')

    @override_settings(ARIA_TRUSTED_PROXY_HOPS=2, ARIA_TRUSTED_PROXY_CIDRS=[])
    def test_two_hops_skip_the_inner_proxy(self):
        self.assertEqual(self.ip(xff='1.1.1.1, 198.51.100.7, 10.0.0.5'), '198.51.100.7')

    @override_settings(ARIA_TRUSTED_PROXY_HOPS=2, ARIA_TRUSTED_PROXY_CIDRS=[])
    def test_short_or_missing_header_falls_back_to_remote_addr(self):
        self.assertEqual(self.ip(xff='198.51.100.7'), '203.0.113.9')
        self.assertEqual(self.ip(), '203.0.113.9')

    @override_settings(ARIA_TRUSTED_PROXY_HOPS=1, ARIA_TRUSTED_PROXY_CIDRS=['10.0.0.0/8'])
    def test_header_is_ignored_unless_the_peer_is_a_trusted_proxy(self):
        self.assertEqual(self.ip(remote='10.1.2.3', xff='198.51.100.7'), '198.51.100.7')
        self.assertEqual(self.ip(remote='203.0.113.9', xff='198.51.100.7'), '203.0.113.9')

    @override_settings(ARIA_TRUSTED_PROXY_HOPS=1, ARIA_TRUSTED_PROXY_CIDRS=[])
    def test_garbage_in_the_header_is_not_used(self):
        self.assertEqual(self.ip(xff='not-an-ip'), '203.0.113.9')
        self.assertEqual(self.ip(xff='2001:db8::1'), '2001:db8::1')

    @override_settings(ARIA_TRUSTED_PROXY_HOPS=1, ARIA_TRUSTED_PROXY_CIDRS=[],
                       ARIA_RATE_LIMITS={'orders_lookup': (1, 900)})
    def test_rate_limit_counts_the_forwarded_client_not_the_proxy(self):
        cache.clear()
        factory = RequestFactory()

        def hit(client):
            request = factory.post('/', REMOTE_ADDR='10.0.0.2', HTTP_X_FORWARDED_FOR=client)
            request.session = SessionStore()  # no session key: count by IP only
            return ratelimit.hit(request, 'orders_lookup')

        self.assertEqual([hit('198.51.100.7'), hit('198.51.100.7'), hit('198.51.100.8')], [True, False, True])


class Ipv6BucketTests(TestCase):
    """L4: one host owns a whole IPv6 /64, so rate limits count the /64, not the address."""

    def setUp(self):
        cache.clear()

    def hit(self, remote):
        request = RequestFactory().post('/', REMOTE_ADDR=remote)
        request.session = SessionStore()  # no session key: count by IP only
        return ratelimit.hit(request, 'orders_lookup')

    def test_bucket_of_each_address_family(self):
        self.assertEqual(ratelimit.ip_bucket('203.0.113.9'), '203.0.113.9')
        self.assertEqual(ratelimit.ip_bucket('2001:db8:1:2:aaaa::1'), '2001:db8:1:2::/64')
        self.assertEqual(ratelimit.ip_bucket('2001:DB8:1:2:0:0:0:9'), '2001:db8:1:2::/64')
        # an IPv4 client seen through an IPv6 socket is the IPv4 address
        self.assertEqual(ratelimit.ip_bucket('::ffff:203.0.113.9'), '203.0.113.9')
        self.assertEqual(ratelimit.ip_bucket('unknown'), 'unknown')

    @override_settings(ARIA_RATE_LIMITS={'orders_lookup': (2, 900)})
    def test_rotating_addresses_inside_one_64_share_a_limit(self):
        results = [self.hit(f'2001:db8:1:2::{n}') for n in range(1, 4)]
        self.assertEqual(results, [True, True, False])
        # the neighbouring /64 is another customer
        self.assertTrue(self.hit('2001:db8:1:3::1'))

    @override_settings(ARIA_RATE_LIMITS={'orders_lookup': (1, 900)})
    def test_ipv4_addresses_are_still_counted_one_by_one(self):
        self.assertEqual([self.hit('203.0.113.9'), self.hit('203.0.113.10')], [True, True])

    def test_sign_in_limits_bucket_ipv6_too(self):
        request = RequestFactory().post('/', REMOTE_ADDR='2001:db8:1:2::1')
        other = RequestFactory().post('/', REMOTE_ADDR='2001:db8:1:2::ffff')
        with override_settings(ARIA_RATE_LIMITS={'login_ip': (2, 900)}):
            ratelimit.login_failed(request, 'a')
            ratelimit.login_failed(other, 'b')
            self.assertTrue(ratelimit.login_limited(other, 'c'))
            ratelimit.clear_login_limits(ip='2001:db8:1:2::77')
            self.assertFalse(ratelimit.login_limited(other, 'c'))
