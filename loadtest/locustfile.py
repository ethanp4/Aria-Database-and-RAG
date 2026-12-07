"""Locust load test for Aria (docs/performance-and-scale.md has the method and the results).

Dev tool only: run it from a host virtualenv against a production-like server (gunicorn,
DEBUG off) on a COPY of the seeded database. Never point it at a real deployment: it places
real orders (FakeGateway test card) and signs in as seeded accounts. ALL DATA IS SYNTHETIC.

Traffic mix (user classes and their pace) is sized so that N users at the default weights give
about N/35 checkouts per second, plus ~20x that in storefront browsing:

  Browser   weight 80  1 page/s each      home, category, search, product
  Buyer     weight 40  1 checkout / 10 s  product -> add to cart -> checkout -> review -> place
  Customer  weight 10  1 page / 2 s       sign in once, order history, order detail, browse
  Staff     weight  8  1 page / 3 s       sign in once, refund queue (filters/search/pages),
                                          refund detail, order list + search, order detail
  Admin     weight  2  1 page / 10 s      sign in once, analytics tabs (mostly cached periods)

Configuration (environment variables):
  ARIA_LOAD_PASSWORD   password of the seeded customers (seed_business --password; required for Customer)
  ARIA_LOAD_STAFF_PASSWORD  password of the seeded staff and admins (seed_business --staff-password;
                       required for Staff/Admin)
  ARIA_LOAD_CUSTOMERS  file with one customer username per line
  ARIA_LOAD_STAFF      file with one staff username per line
  ARIA_LOAD_ADMINS     file with one admin username per line
  ARIA_LOAD_PRODUCTS   comma-separated product ids that have stock (checkout + product pages)
  ARIA_LOAD_CATEGORIES comma-separated category ids (default 1..8)

Example (see loadtest/README.md):
  locust -f loadtest/locustfile.py --host http://127.0.0.1:8100 --headless -u 140 -r 5 -t 5m --csv out/baseline
"""
import os
import random
import re
import time
from collections import Counter

from locust import HttpUser, constant_throughput, events, task

PASSWORD = os.environ.get('ARIA_LOAD_PASSWORD', '')
# seed_business gives staff and admins their own password (--staff-password)
STAFF_PASSWORD = os.environ.get('ARIA_LOAD_STAFF_PASSWORD', '')
SEARCHES = ['mask', 'fins', 'wetsuit', 'regulator', 'bcd', 'snorkel', 'dive computer', 'boots',
            'gloves', 'torch', 'hood', 'zzqqx']
STAFF_SEARCHES = ['nguyen', 'smith', 'roy', 'example.test', 'tremblay', 'garcia']
ANALYTICS_TABS = ['', 'sales/', 'refunds/', 'products/', 'operations/', 'pricing/']

ORDER_LINK = re.compile(r'href="/orders/(\d+)/"')
REFUND_LINK = re.compile(r'href="/staff/refunds/(\d+)/')
STAFF_ORDER_LINK = re.compile(r'href="/staff/orders/(\d+)/"')
CHECKOUT_TOKEN = re.compile(r'name="checkout_token" value="([0-9a-f-]{36})"')
EXPECTED_TOTAL = re.compile(r'name="expected_total" value="([0-9.]+)"')


def _lines(var):
    path = os.environ.get(var)
    if not path:
        return []
    with open(path, encoding='utf-8') as fh:
        return [line.strip() for line in fh if line.strip()]


def _ids(var, default=''):
    return [int(v) for v in (os.environ.get(var) or default).split(',') if v.strip()]


CUSTOMERS = _lines('ARIA_LOAD_CUSTOMERS')
STAFF = _lines('ARIA_LOAD_STAFF')
ADMINS = _lines('ARIA_LOAD_ADMINS')
PRODUCTS = _ids('ARIA_LOAD_PRODUCTS')
CATEGORIES = _ids('ARIA_LOAD_CATEGORIES', '1,2,3,4,5,6,7,8')


def _csrf(client):
    return client.cookies.get('csrftoken', '')


OUTCOMES = Counter()


def _outcome(name):
    """Count a business outcome (confirmed, sold out with no charge, ...). Kept out of Locust's
    request stats so "Aggregated" counts and percentiles are real HTTP requests only."""
    OUTCOMES[name] += 1


@events.test_stop.add_listener
def _report_outcomes(environment, **kwargs):
    seconds = max(time.time() - environment.stats.total.start_time, 1)
    for name, count in sorted(OUTCOMES.items()):
        print(f'OUTCOME {name}: {count} ({count / seconds:.2f}/s)', flush=True)


class _AriaUser(HttpUser):
    """Shared setup. Over HTTPS, Django's CSRF check also requires a same-origin Referer on every
    POST, and Locust sends none, so set one for the whole session (harmless over plain HTTP)."""
    abstract = True

    def on_start(self):
        self.client.headers['Referer'] = self.host.rstrip('/') + '/'


class Browser(_AriaUser):
    """Anonymous storefront traffic."""
    weight = 80
    wait_time = constant_throughput(1)

    @task(3)
    def home(self):
        self.client.get('/', name='/')

    @task(4)
    def category(self):
        self.client.get(f'/browse/?category={random.choice(CATEGORIES)}', name='/browse/?category=[id]')

    @task(2)
    def search(self):
        self.client.get(f'/browse/?q={random.choice(SEARCHES)}', name='/browse/?q=[text]')

    @task(6)
    def product(self):
        self.client.get(f'/products/{random.choice(PRODUCTS)}/', name='/products/[id]/')


class Buyer(_AriaUser):
    """Guest checkout with the approving FakeGateway test card."""
    weight = 40
    wait_time = constant_throughput(0.1)

    @task
    def checkout(self):
        product = random.choice(PRODUCTS)
        self.client.get(f'/products/{product}/', name='/products/[id]/')
        self.client.post(f'/cart/add/{product}/', name='/cart/add/[id]/',
                         data={'csrfmiddlewaretoken': _csrf(self.client), 'quantity': random.choice([1, 1, 2])})
        page = self.client.get('/cart/checkout/', name='/cart/checkout/ GET')
        token = CHECKOUT_TOKEN.search(page.text or '')
        if not token:
            _outcome('checkout: no token (cart empty?)')
            return
        form = {
            'csrfmiddlewaretoken': _csrf(self.client), 'checkout_token': token.group(1),
            'contact_name': 'Load Test', 'contact_email': f'load{random.randint(1, 10**9)}@example.test',
            'ship-line1': '1 Harbour St', 'ship-city': 'Toronto', 'ship-region': 'ON',
            'ship-postal_code': 'M5V 2T6', 'ship-country': 'CA', 'billing_same': 'on',
            'shipping_method': 'STANDARD', 'test_card': 'visa_ok',
        }
        review = self.client.post('/cart/checkout/', name='/cart/checkout/ review',
                                  data={**form, 'action': 'update'})
        total = EXPECTED_TOTAL.search(review.text or '')
        if not total:
            _outcome('checkout: no total')
            return
        with self.client.post('/cart/checkout/', name='/cart/checkout/ place',
                              data={**form, 'expected_total': total.group(1)},
                              catch_response=True) as placed:
            if '/orders/guest/' in placed.url:
                _outcome('checkout: confirmed')
                placed.success()
            elif placed.url.endswith('/cart/'):
                _outcome('checkout: out of stock (no charge)')  # handled business outcome
                placed.success()
            elif placed.ok:
                placed.failure('checkout did not confirm')


class _SignedIn(_AriaUser):
    abstract = True
    usernames = []
    password = PASSWORD

    def on_start(self):
        super().on_start()
        self.client.get('/login/', name='/login/ GET')
        username = random.choice(self.usernames)
        with self.client.post('/login/', name='/login/ POST', catch_response=True, data={
                'csrfmiddlewaretoken': _csrf(self.client), 'username': username, 'password': self.password}) as r:
            if '/login/' in r.url:
                r.failure(f'sign-in failed for {username}')


class Customer(_SignedIn):
    weight = 10
    wait_time = constant_throughput(0.5)
    usernames = CUSTOMERS

    @task(4)
    def history(self):
        page = self.client.get('/orders/', name='/orders/')
        ids = ORDER_LINK.findall(page.text or '')
        if ids:
            self.client.get(f'/orders/{random.choice(ids)}/', name='/orders/[id]/')

    @task(2)
    def browse(self):
        self.client.get(f'/browse/?category={random.choice(CATEGORIES)}', name='/browse/?category=[id]')


class Staff(_SignedIn):
    weight = 8
    wait_time = constant_throughput(1 / 3)
    usernames = STAFF
    password = STAFF_PASSWORD

    @task(5)
    def refund_queue(self):
        params = random.choice(['', '?status=requested', '?sort=risk', '?page=2', '?risk=high',
                                f'?q={random.choice(STAFF_SEARCHES)}'])
        page = self.client.get(f'/staff/refunds/{params}', name='/staff/refunds/?[filters]')
        ids = REFUND_LINK.findall(page.text or '')
        if ids:
            self.client.get(f'/staff/refunds/{random.choice(ids)}/', name='/staff/refunds/[id]/')

    @task(3)
    def orders(self):
        params = random.choice(['', '?page=3', '?status=CONFIRMED', f'?q={random.choice(STAFF_SEARCHES)}'])
        page = self.client.get(f'/staff/orders/{params}', name='/staff/orders/?[filters]')
        ids = STAFF_ORDER_LINK.findall(page.text or '')
        if ids:
            self.client.get(f'/staff/orders/{random.choice(ids)}/', name='/staff/orders/[id]/')

    @task(1)
    def console(self):
        self.client.get('/console/', name='/console/')


class Admin(_SignedIn):
    weight = 2
    wait_time = constant_throughput(0.1)
    usernames = ADMINS
    password = STAFF_PASSWORD

    @task
    def analytics(self):
        tab = random.choice(ANALYTICS_TABS)
        period = random.choice(['', '', '', '30d', '12m'])  # mostly the default (quarter to date)
        query = f'?period={period}' if period else ''
        self.client.get(f'/analytics/{tab}{query}', name=f'/analytics/{tab}')
