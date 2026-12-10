"""seed_business generator: 12 months of synthetic Aria business data.

Speed: rows are built in memory and written with bulk_create in batches, inside ONE transaction
(a failure leaves nothing behind). Correctness: every row satisfies what the services enforce,
and core/seed/verify.py re-checks it with aggregate SQL afterwards:

- orders: totals from orders.pricing.quote(); unit prices from orders.pricing.current_prices()
  (list price at the time + the promotion active then); CONFIRMED/SHIPPED/DELIVERED/REFUNDED have
  a CAPTURED (or fully REFUNDED) confirmed_payment; PAYMENT_FAILED/OUT_OF_STOCK have none.
- stock: simulated in time order; every change is an InventoryMovement (opening balance,
  SALE, RESTOCK, REFUND restock); stock never goes below zero; final stock = sum of movements.
- refunds (core/seed/refunds.py): replayed in time order against the database so the
  refunds/services.py helpers can be reused as they are: assess_risk() (risk score/level/factors),
  _line_amounts() (item price + item tax share, never shipping), _days_since_delivery() (30-day
  window). Damaged/not as
  described are written off (no restock). Payment.refunded_amount = refunded refunds;
  RefundEvent rows follow each status path; version = number of events. Duplicate attempts
  become DuplicateRefundFlag rows.

Synthetic data only (core/seed/names.py). Passwords are hashed once by the caller.
"""
import bisect
import heapq
import math
import random
import uuid
from collections import OrderedDict, defaultdict
from datetime import datetime, time, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal

from django.core.management.color import no_style
from django.db import connection

from accounts.models import ROLE_ADMIN, ROLE_CUSTOMER, ROLE_STAFF, Account, Address, Profile
from core.models import SupportMessage
from orders.models import Carrier, Order, OrderItem
from orders.pricing import current_prices, quote
from payments.models import Payment
from products.categories import storefront_defaults
from products.models import Category, InventoryMovement, PriceChange, Product, Promotion
from products.photos import photo_for
from refunds.models import DuplicateRefundFlag, Refund, RefundEvent, RefundItem
from refunds.services import RETURN_WINDOW_DAYS

from . import catalogue, places
from .common import BATCH, _money, _next_id, _pick, _slug, historical_timestamps, scaled
from .refunds import RefundsMixin
from .names import FIRST_NAMES, LAST_NAMES

BASE = {'customers': 60_000, 'staff': 350, 'admins': 10, 'orders': 120_000}
ORDER_CHUNK = 5_000

# seasonality: northern summer peak, Nov/Dec bump (Black Friday week boosted separately)
MONTH_WEIGHT = {1: 0.78, 2: 0.72, 3: 0.85, 4: 0.95, 5: 1.10, 6: 1.30, 7: 1.42, 8: 1.30,
                9: 0.98, 10: 0.82, 11: 1.12, 12: 1.20}
WEEKDAY_WEIGHT = (1.00, 1.02, 1.00, 0.98, 0.95, 0.97, 1.08)  # Mon..Sun
# UTC hour of day (North American evenings are 00-04 UTC)
HOUR_WEIGHT = (6, 5, 4, 3, 2, 1, 1, 1, 1, 1, 1, 2, 3, 4, 5, 6, 6, 6, 6, 6, 6, 6, 7, 7)

GUEST_SHARE = 0.18
LINES_DIST = ((1, 50), (2, 30), (3, 14), (4, 6))
SHIPPING_DIST = (('STANDARD', 70), ('EXPRESS', 22), ('PRIORITY', 8))
METHOD_DIST = (('CREDIT_CARD', 68), ('DEBIT_CARD', 14), ('PAYPAL', 15), ('GIFT_CARD', 3))
CARD_BRANDS = (('Visa', 55), ('Mastercard', 35), ('Amex', 10))
CARRIERS = (
    ('Canada Post', 'https://example.com/track/{tracking_number}'),
    ('Purolator', 'https://example.com/track/{tracking_number}'),
    ('UPS', 'https://example.com/track/{tracking_number}'),
    ('FedEx', 'https://example.com/track/{tracking_number}'),
    ('USPS', 'https://example.com/track/{tracking_number}'),
)
CARRIER_DIST = {'CA': (('Canada Post', 50), ('Purolator', 25), ('UPS', 15), ('FedEx', 10)),
                'US': (('UPS', 45), ('FedEx', 30), ('USPS', 25))}
REMOTE_REGIONS = {('CA', 'NT'), ('CA', 'NU'), ('CA', 'YT'), ('US', 'AK'), ('US', 'HI')}

# payment outcome thresholds (cumulative): ~97% captured
P_DECLINED, P_AUTH_TIMEOUT, P_CAPTURE_TIMEOUT, P_OUT_OF_STOCK = 0.018, 0.024, 0.027, 0.029

REFUND_RATE = 0.040          # of delivered account orders (guests can't request refunds) ~4% overall
HEAVY_REFUNDER_SHARE = 0.005
DEPARTMENTS = (  # staff role only; admins are 'management'
    ('fulfilment', 52, ('Warehouse associate', 'Picker and packer', 'Fulfilment lead',
                        'Inventory coordinator', 'Shift supervisor')),
    ('customer_service', 26, ('Customer service agent', 'Senior customer service agent',
                              'Refunds specialist', 'Dive gear advisor', 'Customer service team lead')),
    ('finance', 10, ('Accounts clerk', 'Payments analyst', 'Refunds and reconciliation analyst',
                     'Finance team lead')),
    ('delivery', 12, ('Dispatch coordinator', 'Carrier relations coordinator', 'Delivery operations lead')),
)
ADMIN_TITLES = ('Operations director', 'E-commerce manager', 'Catalogue manager', 'Finance director',
                'Customer experience manager', 'Fulfilment manager', 'Pricing manager',
                'Head of customer service', 'Inventory planning manager', 'Systems administrator')

SUPPORT_BODIES = {
    'order': ('Can you tell me when my order will ship?', 'My tracking has not updated for three days.',
              'I need to change the delivery address on my order.', 'Is my order still on time for next week?'),
    'sizing': ('I am 178 cm and 80 kg, which wetsuit size should I get?',
               'Do your fins run small? I wear a US 9.', 'Which BCD size fits a 100 cm chest?'),
    'returns': ('How do I return an item that does not fit?', 'When will I see my refund?',
                'The mask arrived scratched, what should I do?'),
    'servicing': ('Do you service regulators? Mine is due.', 'Can you replace an inflator hose?',
                  'How often should a dive computer battery be replaced?'),
    'other': ('Do you ship to Nunavut?', 'Do you offer gift cards?', 'Is there a store I can visit?'),
}


class Seeder(RefundsMixin):
    def __init__(self, *, scale, seed, password_hash, staff_password_hash, now, log):
        self.scale = scale
        self.rng = random.Random(seed)
        self.password_hash = password_hash  # customers
        self.staff_password_hash = staff_password_hash  # staff and admins: never the customers' password
        self.now = now.replace(microsecond=0)
        self.start = self.now - timedelta(days=365)
        self.log = log
        self.counts = defaultdict(int)

    def _uuid(self):
        return uuid.UUID(int=self.rng.getrandbits(128), version=4)

    def _hex(self, n):
        return f'{self.rng.getrandbits(n * 4):0{n}x}'

    def _between(self, a, b):
        return a + timedelta(seconds=self.rng.uniform(0, max(0.0, (b - a).total_seconds())))

    # --- entry point ---------------------------------------------------------------------

    def run(self):
        with historical_timestamps():
            self.carriers()
            self.catalogue()
            self.people()
            self.promotions_and_price_changes()
            self.orders()
            self.refunds()
            self.support_messages()
            self.finish_stock()
            self.reset_sequences()
        return dict(self.counts)

    def _bulk(self, model, rows, key=None):
        if rows:
            model.objects.bulk_create(rows, batch_size=BATCH)
            self.counts[key or model._meta.db_table] += len(rows)

    # --- reference data ------------------------------------------------------------------

    def carriers(self):
        self.carrier_ids = {}
        for name, template in CARRIERS:
            carrier, _ = Carrier.objects.get_or_create(name=name, defaults={'tracking_url_template': template})
            self.carrier_ids[name] = carrier.pk

    def catalogue(self):
        rng = self.rng
        cats = {}
        for name, description, _ in catalogue.CATEGORIES:
            cats[name], _ = Category.objects.get_or_create(
                name=name, defaults={'description': description, **storefront_defaults(name)})
        defs = catalogue.products()
        total_pop = sum(d.popularity for d in defs)
        units_per_day = BASE['orders'] * self.scale * 2.0 / 365 * 1.5  # at the summer peak
        next_pk = _next_id(Product)
        self.products = []  # Product instances (pk set), index-aligned with self.defs
        self.defs = defs
        self.stock, self.reorder, self.target = {}, {}, {}
        opening = self.start - timedelta(days=1)
        # a few lines launched during the year, a few discontinued, two hit by a supplier delay
        idx = list(range(len(defs)))
        rng.shuffle(idx)
        self.launched_at = {i: self._between(self.start + timedelta(days=90), self.start + timedelta(days=240))
                            for i in idx[:4]}
        self.discontinued_at = {i: self._between(self.start + timedelta(days=200), self.now - timedelta(days=60))
                                for i in idx[4:7]}
        self.supplier_delay = set(idx[7:9])
        for i, d in enumerate(defs):
            daily = units_per_day * d.popularity / total_pop
            reorder = max(3, math.ceil(daily * 9))
            target = reorder + max(6, math.ceil(daily * 25))
            price = Decimal(d.price)
            created = self.launched_at.get(i, opening - timedelta(days=rng.randint(30, 900)))
            p = Product(
                product_id=next_pk + i, sku=d.sku, name=d.name, description=d.description,
                category_id=cats[d.category].pk, unit_price=price,
                cost=_money(price * Decimal(str(round(rng.uniform(0.45, 0.62), 3)))),
                currency='CAD', stock_quantity=target, image=photo_for(d.category, d.name, d.attributes),
                size_chart=d.size_chart, attributes=d.attributes, reorder_level=reorder,
                is_active=i not in self.discontinued_at, created_at=created, updated_at=created,
            )
            self.products.append(p)
            self.stock[i], self.reorder[i], self.target[i] = target, reorder, target
        self._bulk(Product, self.products)
        self.movements = [InventoryMovement(product_id=p.pk, change_qty=p.stock_quantity, reason='ADJUSTMENT',
                                            created_at=p.created_at if i in self.launched_at else opening)
                          for i, p in enumerate(self.products)]
        self.counts['categories'] = len(cats)
        # demand tables per month: popularity x season
        self.month_cum = {}
        for month in range(1, 13):
            summer = 1 + 0.6 * math.cos(2 * math.pi * (month - 7) / 12)
            cold = 1 + 0.5 * math.cos(2 * math.pi * (month - 12) / 12)
            total, cum = 0.0, []
            for d in defs:
                total += d.popularity * {'summer': summer, 'cold': cold}.get(d.season, 1.0)
                cum.append(total)
            self.month_cum[month] = cum

    # --- people --------------------------------------------------------------------------

    def _person(self):
        return self.rng.choice(FIRST_NAMES), self.rng.choice(LAST_NAMES)

    def _username(self, first, last):
        while True:
            name = f'{_slug(first)}.{_slug(last)}{self.rng.randint(1, 9999)}'
            if name not in self.usernames:
                self.usernames.add(name)
                return name

    def _region(self, country):
        codes, cum = self.region_tables[country]
        return self.rng.choices(codes, cum_weights=cum)[0]

    def _location(self):
        country = _pick(self.rng, places.COUNTRY_WEIGHTS)
        return country, self._region(country)

    def people(self):
        rng = self.rng
        self.usernames = set(Account.objects.values_list('username', flat=True))
        emails = set(Profile.objects.values_list('email', flat=True))
        self.region_tables = {c: places.region_table(c) for c in places.REGIONS}
        next_account = _next_id(Account)
        accounts, profiles, addresses = [], [], []

        def add(role, first, last, created, email_domain, department='', title='', country=None, region=None):
            nonlocal next_account
            username = self._username(first, last)
            email = f'{username}@{email_domain}'
            while email in emails:  # an existing account took it
                username = self._username(first, last)
                email = f'{username}@{email_domain}'
            emails.add(email)
            account_id = next_account
            next_account += 1
            password_hash = self.password_hash if role == ROLE_CUSTOMER else self.staff_password_hash
            accounts.append(Account(account_id=account_id, username=username, password_hash=password_hash,
                                    account_type=role, created_at=created))
            country, region = (country, region) if country else self._location()
            profiles.append(Profile(
                account_id=account_id, first_name=first, last_name=last, email=email,
                phone=places.phone(rng, country, region) if rng.random() < 0.7 or role != ROLE_CUSTOMER else None,
                department=department, job_title=title, created_at=created, updated_at=created,
                # synthetic addresses, treated as verified so the demo sends order emails
                email_verified_at=created,
            ))
            return account_id, username, email, country, region

        # staff and admins: all hired before the 12-month window
        total_staff = scaled(BASE['staff'], self.scale, 5)
        n_admins = scaled(BASE['admins'], self.scale, 1)
        self.staff_by_dept = defaultdict(list)
        self.admin_ids = []
        self.sample_logins = {}
        for i in range(total_staff):
            first, last = self._person()
            hired = self.start - timedelta(days=rng.randint(10, 3000), seconds=rng.randint(0, 86399))
            if i < n_admins:
                aid, username, *_ = add(ROLE_ADMIN, first, last, hired, 'staff.example.test', 'management',
                                        ADMIN_TITLES[i % len(ADMIN_TITLES)])
                self.admin_ids.append(aid)
                self.sample_logins.setdefault('admin', username)
                continue
            j = i - n_admins
            if j < len(DEPARTMENTS):  # every department has someone, even at a tiny scale
                dept, _, titles = DEPARTMENTS[j]
            else:
                dept, _, titles = rng.choices(DEPARTMENTS, weights=[d[1] for d in DEPARTMENTS])[0]
            aid, username, *_ = add(ROLE_STAFF, first, last, hired, 'staff.example.test', dept, rng.choice(titles))
            self.staff_by_dept[dept].append(aid)
            self.sample_logins.setdefault(f'staff ({dept})', username)
        self.counts['staff_accounts'] = total_staff - n_admins
        self.counts['admin_accounts'] = n_admins

        # customers: 65% joined before the window, the rest during it
        n_customers = scaled(BASE['customers'], self.scale, 10)
        customers = []
        for _ in range(n_customers):
            first, last = self._person()
            if rng.random() < 0.65:
                created = self.start - timedelta(seconds=rng.uniform(1, 3 * 365 * 86400))
            else:
                created = self._between(self.start, self.now - timedelta(hours=2))
            country, region = self._location()
            aid, username, email, *_ = add(ROLE_CUSTOMER, first, last, created, 'example.test',
                                           country=country, region=region)
            ship = places.address(rng, country, region)
            addresses.append(Address(account_id=aid, address_type='SHIPPING', is_default=True,
                                     created_at=created, **ship))
            bill = ship
            if rng.random() < 0.35:
                bill_region = region if rng.random() < 0.8 else self._region(country)
                bill = places.address(rng, country, bill_region)
                addresses.append(Address(account_id=aid, address_type='BILLING', is_default=True,
                                         created_at=created, **bill))
            if rng.random() < 0.10:  # e.g. a cottage or a dive buddy's place
                extra_country, extra_region = self._location()
                addresses.append(Address(account_id=aid, address_type='SHIPPING', is_default=False,
                                         created_at=created, **places.address(rng, extra_country, extra_region)))
            heavy = rng.random() < HEAVY_REFUNDER_SHARE
            weight = min(rng.paretovariate(1.6), 25.0) * (6 if heavy else 1)
            customers.append({'id': aid, 'name': f'{first} {last}', 'email': email, 'created': created,
                              'ship': ship, 'bill': bill, 'heavy': heavy, 'weight': weight})
            self.sample_logins.setdefault('customer', username)
        if customers and not any(c['heavy'] for c in customers):
            customers[rng.randrange(len(customers))]['heavy'] = True
        customers.sort(key=lambda c: c['created'])
        self.customers = customers
        self.customer_created = [c['created'] for c in customers]
        total, self.customer_cum = 0.0, []
        for c in customers:
            total += c['weight']
            self.customer_cum.append(total)
        self.counts['customer_accounts'] = n_customers

        self._bulk(Account, accounts)
        self._bulk(Profile, profiles)
        self._bulk(Address, addresses)

    # --- promotions and list-price changes -----------------------------------------------

    def _recent(self, month, day, length_days):
        """The latest start date (month/day) whose promotion has ended by now and is in the window."""
        for year in (self.now.year, self.now.year - 1):
            start = datetime(year, month, day, 5, 0, tzinfo=dt_timezone.utc)
            if start + timedelta(days=length_days) < self.now and start >= self.start:
                return start
        return self.start + timedelta(days=7)

    def _black_friday(self):
        for year in (self.now.year, self.now.year - 1):
            nov1 = datetime(year, 11, 1, 5, 0, tzinfo=dt_timezone.utc)
            thursday = nov1 + timedelta(days=(3 - nov1.weekday()) % 7 + 21)
            friday = thursday + timedelta(days=1)
            if friday + timedelta(days=4) < self.now and friday >= self.start:
                return friday
        return self.start + timedelta(days=30)

    def promotions_and_price_changes(self):
        rng = self.rng
        cats = dict(Category.objects.values_list('name', 'pk'))
        admin = self.admin_ids[0]
        self.black_friday = self._black_friday()
        boxing = self._recent(12, 26, 8)
        plan = (
            ('Spring dive show', 15, self._recent(4, 10, 10), 10, 'Masks & Snorkels', None),
            ('Summer fin sale', 10, self._recent(7, 1, 14), 14, 'Fins & Boots', None),
            ('Black Friday dive computers', 20, self.black_friday, 4, 'Dive Computers & Instruments', None),
            ('Boxing week lights and bags', 25, boxing, 8, None, ('LGT-PR1', 'LGT-BK1', 'LGT-VID', 'ACC-RLR',
                                                                  'ACC-MSH', 'ACC-DRY')),
            ('Cold-water wetsuit event', 15, self.now - timedelta(days=5), 21, 'Wetsuits & Exposure', None),
        )
        by_sku = {p.sku: p for p in self.products}
        promos, links = [], []
        self.promo_bounds = set()
        for name, pct, starts, days, category, skus in plan:
            ends = starts + timedelta(days=days)
            created = starts - timedelta(days=rng.randint(3, 14))
            promo = Promotion(name=name, percent_off=pct, starts_at=starts, ends_at=ends,
                              category_id=cats[category] if category else None, created_by_id=admin,
                              is_active=True, created_at=created, updated_at=created)
            promos.append((promo, skus))
            self.promo_bounds.update({starts, ends})
        self._bulk(Promotion, [p for p, _ in promos])
        Through = Promotion.products.through
        for promo, skus in promos:
            for sku in skus or ():
                links.append(Through(promotion_id=promo.pk, product_id=by_sku[sku].pk))
        Through.objects.bulk_create(links)

        # list-price changes during the year: the catalogue price is today's price
        self.price_changes = defaultdict(list)  # index -> [(at, old, new)]
        changes = []
        for i in rng.sample(range(len(self.products)), 12):
            p = self.products[i]
            at = self._between(self.start + timedelta(days=20), self.now - timedelta(days=10))
            old = _money(p.unit_price * Decimal(str(round(rng.choice((0.9, 0.93, 0.95, 1.05, 1.08)), 2))))
            self.price_changes[i].append((at, old, p.unit_price))
            changes.append(PriceChange(product_id=p.pk, old_price=old, new_price=p.unit_price,
                                       changed_by_id=rng.choice(self.admin_ids),
                                       source=rng.choice(('set_price', 'product_edit')), changed_at=at))
            p.updated_at = at
        self._bulk(PriceChange, changes)

        # price epochs: list prices and promotions are constant between these instants
        bounds = sorted({self.start - timedelta(days=1)} | self.promo_bounds
                        | {at for v in self.price_changes.values() for at, _, _ in v})
        self.epochs = bounds
        self.epoch_prices = []
        for at in bounds:
            snapshot = []
            for i, p in enumerate(self.products):
                price = p.unit_price
                for changed_at, old, _new in self.price_changes.get(i, ()):
                    if at < changed_at:
                        price = old
                snapshot.append(Product(product_id=p.pk, category_id=p.category_id, unit_price=price))
            prices = current_prices(snapshot, at)
            self.epoch_prices.append([prices[p.pk] for p in snapshot])

    def _price(self, i, at):
        return self.epoch_prices[bisect.bisect_right(self.epochs, at) - 1][i]

    # --- orders --------------------------------------------------------------------------

    def _order_times(self, n):
        rng = self.rng
        days, cum, total = [], [], 0.0
        day0 = datetime.combine(self.start.date(), time.min, tzinfo=dt_timezone.utc)
        bf = self.black_friday
        d = day0
        while d < self.now:
            w = MONTH_WEIGHT[d.month] * WEEKDAY_WEIGHT[d.weekday()]
            if bf.date() - timedelta(days=1) <= d.date() <= bf.date() + timedelta(days=3):
                w *= 1.9  # Black Friday to Cyber Monday
            elif d.month == 12 and d.day <= 20:
                w *= 1.12
            elif d.month == 12 and d.day in (24, 25):
                w *= 0.5
            lo, hi = max(d, self.start), min(d + timedelta(days=1), self.now)
            w *= (hi - lo).total_seconds() / 86400
            if w > 0:
                total += w
                days.append((lo, hi))
                cum.append(total)
            d += timedelta(days=1)
        times = []
        hours = list(range(24))
        for lo, hi in rng.choices(days, cum_weights=cum, k=n):
            for _ in range(20):
                t = lo.replace(hour=0, minute=0, second=0) + timedelta(
                    hours=rng.choices(hours, weights=HOUR_WEIGHT)[0], seconds=rng.randint(0, 3599))
                if lo <= t < hi:
                    break
            else:
                t = self._between(lo, hi - timedelta(seconds=1))
            times.append(t)
        times.sort()
        return times

    def _available(self, i, t):
        launched = self.launched_at.get(i)
        gone = self.discontinued_at.get(i)
        return (launched is None or t >= launched) and (gone is None or t < gone)

    def _apply_restocks(self, t):
        while self.restock_heap and self.restock_heap[0][0] <= t:
            arrival, i = heapq.heappop(self.restock_heap)
            self.pending.discard(i)
            if i in self.discontinued_at and arrival >= self.discontinued_at[i]:
                continue
            qty = self.target[i] - self.stock[i]
            if qty > 0:
                self.stock[i] += qty
                self.movements.append(InventoryMovement(product_id=self.products[i].pk, change_qty=qty,
                                                        reason='RESTOCK', created_at=arrival))

    def _schedule_restock(self, i, t):
        if i in self.pending or self.stock[i] > self.reorder[i]:
            return
        if i in self.discontinued_at and t >= self.discontinued_at[i] - timedelta(days=30):
            return  # running down stock before discontinuing
        arrival = t + timedelta(days=self.rng.uniform(4, 10))
        if i in self.supplier_delay and arrival > self.now - timedelta(days=75):
            return  # the supplier has not delivered since: these end the year out of stock
        self.pending.add(i)
        heapq.heappush(self.restock_heap, (arrival, i))

    def _pick_lines(self, t):
        rng = self.rng
        cum = self.month_cum[t.month]
        n_lines = _pick(rng, LINES_DIST)
        lines = OrderedDict()
        for _ in range(n_lines):
            for _attempt in range(8):
                i = bisect.bisect_left(cum, rng.random() * cum[-1])
                if i in lines or not self._available(i, t):
                    continue
                price = self.products[i].unit_price
                qty = rng.choice((1, 1, 2, 3)) if price < 30 else (2 if rng.random() < 0.08 else 1)
                if self.stock[i] < qty:
                    qty = 1
                if self.stock[i] >= qty:
                    lines[i] = qty
                    break
        return lines

    def _tracking(self, carrier):
        rng = self.rng
        if carrier == 'UPS':
            return '1Z' + ''.join(rng.choice('0123456789ABCDEFGHJKLMNPRSTVWXYZ') for _ in range(16))
        digits = {'Canada Post': 16, 'Purolator': 12, 'FedEx': 12, 'USPS': 22}[carrier]
        return ''.join(str(rng.randint(0, 9)) for _ in range(digits))

    def orders(self):
        rng = self.rng
        n = scaled(BASE['orders'], self.scale, 20)
        times = self._order_times(n)
        self.restock_heap, self.pending = [], set()
        self.awaiting_shipment = []
        next_order, next_item, next_payment = _next_id(Order), _next_id(OrderItem), _next_id(Payment)
        orders, items, payments = [], [], []
        self.refund_candidates = []
        self.support_candidates = []
        self.order_status = {}
        guest_n = 0

        for t in times:
            self._apply_restocks(t)
            # who: a customer who had an account by then, else a guest
            k = bisect.bisect_left(self.customer_created, t)
            customer = None
            if k and rng.random() >= GUEST_SHARE:
                x = rng.random() * self.customer_cum[k - 1]
                customer = self.customers[min(bisect.bisect_left(self.customer_cum, x), k - 1)]
            if customer:
                name, email, ship, bill = customer['name'], customer['email'], customer['ship'], customer['bill']
            else:
                first, last = self._person()
                guest_n += 1
                name, email = f'{first} {last}', f'{_slug(first)}.{_slug(last)}.g{guest_n}@example.test'
                country, region = self._location()
                ship = places.address(rng, country, region)
                bill = ship if rng.random() < 0.85 else places.address(rng, country, region)

            lines = self._pick_lines(t)
            outcome = rng.random()
            if not lines:  # nothing orderable in stock: the race the checkout guards against
                i = bisect.bisect_left(self.month_cum[t.month], rng.random() * self.month_cum[t.month][-1])
                lines, outcome = OrderedDict([(i, 1)]), P_CAPTURE_TIMEOUT
            order_id, payment_id = next_order, next_payment
            next_order += 1
            next_payment += 1
            subtotal = Decimal('0.00')
            line_rows = []
            for i in sorted(lines, key=lambda j: self.products[j].pk):  # place_order sorts by product id
                price = self._price(i, t)
                line_total = _money(price * lines[i])
                subtotal += line_total
                line_rows.append(OrderItem(order_item_id=next_item, order_id=order_id,
                                           product_id=self.products[i].pk, quantity=lines[i],
                                           unit_price=price, line_total=line_total))
                next_item += 1
            items.extend(line_rows)
            method = _pick(rng, SHIPPING_DIST)
            q = quote(subtotal, method, ship['country'], ship['region'])

            pay_method = _pick(rng, METHOD_DIST)
            last4 = None if pay_method == 'PAYPAL' else f'{rng.randint(0, 9999):04d}'
            brand = _pick(rng, CARD_BRANDS) if pay_method in ('CREDIT_CARD', 'DEBIT_CARD') else ''
            token = f'tok_{self._hex(24)}'
            ref = f'fake_tok_ok_{self._hex(32)}'
            confirmed_at = t + timedelta(seconds=rng.randint(2, 20))
            order = Order(
                order_id=order_id, account_id=customer['id'] if customer else None,
                contact_name=name, contact_email=email,
                ship_line1=ship['line1'], ship_line2=ship['line2'], ship_city=ship['city'],
                ship_region=ship['region'], ship_postal_code=ship['postal_code'], ship_country=ship['country'],
                bill_line1=bill['line1'], bill_line2=bill['line2'], bill_city=bill['city'],
                bill_region=bill['region'], bill_postal_code=bill['postal_code'], bill_country=bill['country'],
                shipping_method=method, subtotal=q.subtotal, shipping_cost=q.shipping_cost,
                tax_amount=q.tax_amount, total_amount=q.total, checkout_token=self._uuid(),
                created_at=t, updated_at=confirmed_at,
            )
            payment = Payment(payment_id=payment_id, order_id=order_id, amount=q.total, method_type=pay_method,
                              token=token, last4=last4, card_brand=brand, created_at=t + timedelta(seconds=1))
            if outcome < P_DECLINED:
                order.status, payment.status, payment.gateway_ref = 'PAYMENT_FAILED', 'DECLINED', None
            elif outcome < P_AUTH_TIMEOUT:
                order.status, payment.status, payment.gateway_ref = 'PAYMENT_FAILED', 'FAILED', None
            elif outcome < P_CAPTURE_TIMEOUT:  # authorized, capture timed out: voided, stock rolled back
                order.status, payment.status, payment.gateway_ref = 'PAYMENT_FAILED', 'FAILED', ref
            elif outcome < P_OUT_OF_STOCK:  # authorized, stock gone before commit: voided
                order.status, payment.status, payment.gateway_ref = 'OUT_OF_STOCK', 'VOIDED', ref
            else:
                payment.status, payment.gateway_ref = 'CAPTURED', ref
                order.status, order.confirmed_payment_id, order.confirmed_at = 'CONFIRMED', payment_id, confirmed_at
                for row in line_rows:
                    i = self.index_by_pk[row.product_id]
                    self.stock[i] -= row.quantity
                    self.movements.append(InventoryMovement(product_id=row.product_id, change_qty=-row.quantity,
                                                            reason='SALE', reference_order_id=order_id,
                                                            created_at=confirmed_at))
                    self._schedule_restock(i, confirmed_at)
                self._ship(order, customer, line_rows, payment)
            orders.append(order)
            payments.append(payment)
            self.order_status[order.status] = self.order_status.get(order.status, 0) + 1
            if order.status != 'PAYMENT_FAILED' and order.status != 'OUT_OF_STOCK' and rng.random() < 0.03:
                self.support_candidates.append((order, customer))
            if len(orders) >= ORDER_CHUNK:
                self._flush_orders(orders, items, payments)
                orders, items, payments = [], [], []
        self._apply_restocks(self.now)
        self._flush_orders(orders, items, payments)
        self._ensure_open_orders()

    @property
    def index_by_pk(self):
        if not hasattr(self, '_index_by_pk'):
            self._index_by_pk = {p.pk: i for i, p in enumerate(self.products)}
        return self._index_by_pk

    def _ship(self, order, customer, line_rows, payment):
        rng = self.rng
        delay = min(rng.lognormvariate(math.log(18), 0.6), 120.0)
        if order.confirmed_at.weekday() >= 5:
            delay += rng.uniform(6, 30)
        shipped = order.confirmed_at + timedelta(hours=delay)
        if shipped > self.now:
            self.awaiting_shipment.append(order)
            return
        country = order.ship_country
        carrier = _pick(rng, CARRIER_DIST[country])
        order.status, order.shipped_at, order.updated_at = 'SHIPPED', shipped, shipped
        order.carrier_id, order.tracking_number = self.carrier_ids[carrier], self._tracking(carrier)
        lo, hi = {'STANDARD': (3, 7), 'EXPRESS': (2, 3), 'PRIORITY': (1, 2)}[order.shipping_method]
        transit = rng.uniform(lo, hi) + (1 if country == 'US' else 0)
        if (country, order.ship_region) in REMOTE_REGIONS:
            transit += rng.uniform(2, 4)
        late = rng.random() < 0.04
        if late:
            transit += rng.uniform(3, 8)
        delivered = shipped + timedelta(days=transit)
        if delivered > self.now:
            return
        order.status, order.delivered_at, order.updated_at = 'DELIVERED', delivered, delivered
        if customer is None:
            return
        rate = REFUND_RATE * (10 if customer['heavy'] else 1) * (2 if late else 1)
        if rng.random() < min(rate, 0.6):
            self.refund_candidates.append({
                'order': order, 'customer': customer, 'payment_id': payment.pk, 'payment_amount': payment.amount,
                'lines': [(row.order_item_id, row.product_id, row.quantity, row.unit_price) for row in line_rows],
                'late': late,
            })

    def _ensure_open_orders(self):
        # the staff order list always has a few orders awaiting shipment
        self.awaiting_shipment = [o for o in self.awaiting_shipment if o.status == 'CONFIRMED']
        if self.awaiting_shipment:
            return
        recent = (Order.objects.filter(status='SHIPPED', refunds__isnull=True)
                  .order_by('-created_at')[:3])
        ids = [o.pk for o in recent]
        Order.objects.filter(pk__in=ids).update(status='CONFIRMED', carrier=None, tracking_number=None,
                                                shipped_at=None, delivered_at=None)
        self.order_status['CONFIRMED'] = self.order_status.get('CONFIRMED', 0) + len(ids)
        self.order_status['SHIPPED'] = self.order_status.get('SHIPPED', 0) - len(ids)

    def _flush_orders(self, orders, items, payments):
        self._bulk(Order, orders)
        self._bulk(OrderItem, items)
        self._bulk(Payment, payments)
        self._bulk(InventoryMovement, self.movements, 'inventory_movements')
        self.movements = []

    # --- support messages ----------------------------------------------------------------

    def support_messages(self):
        rng = self.rng
        rows = []
        subjects = ('order', 'returns', 'sizing', 'servicing', 'other')
        for order, customer in self.support_candidates:
            at = order.created_at + timedelta(hours=rng.uniform(1, 20 * 24))
            if at > self.now:
                continue
            subject = rng.choices(subjects, weights=(40, 25 if order.delivered_at else 5, 15, 8, 12))[0]
            linked = rng.random() > 0.05
            rows.append(self._message(at, subject, order.contact_name, order.contact_email,
                                      customer['id'] if customer else None,
                                      order.pk if linked else None, f'AR-{order.pk:06d}'))
        # questions before buying (no order): customers and guests
        for _ in range(max(1, len(self.support_candidates) // 6)):
            at = self._between(self.start, self.now)
            subject = rng.choice(('sizing', 'servicing', 'other'))
            if self.customers and rng.random() < 0.6:
                c = rng.choice(self.customers)
                if c['created'] > at:
                    at = self._between(c['created'], self.now)
                rows.append(self._message(at, subject, c['name'], c['email'], c['id'], None, ''))
            else:
                first, last = self._person()
                email = f'{_slug(first)}.{_slug(last)}.q{rng.randint(1, 99999)}@example.test'
                rows.append(self._message(at, subject, f'{first} {last}', email, None, None, ''))
        rows.sort(key=lambda m: m.created_at)
        self._bulk(SupportMessage, rows, 'support_messages')

    def _message(self, at, subject, name, email, account_id, order_id, reference):
        rng = self.rng
        age = (self.now - at).total_seconds() / 3600
        if age > 96:
            status = 'closed' if rng.random() < 0.92 else 'in_progress'
        elif age > 24:
            status = rng.choices(('closed', 'in_progress', 'new'), weights=(50, 35, 15))[0]
        else:
            status = 'new' if rng.random() < 0.7 else 'in_progress'
        updated = at if status == 'new' else min(self.now, at + timedelta(hours=rng.uniform(0.5, min(age, 72))))
        return SupportMessage(account_id=account_id, name=name, email=email, order_id=order_id,
                              order_reference=reference, subject=subject,
                              body=rng.choice(SUPPORT_BODIES[subject]), status=status,
                              submission_key=self._uuid(), created_at=at, updated_at=updated)

    # --- finish --------------------------------------------------------------------------

    def finish_stock(self):
        self._bulk(InventoryMovement, self.movements, 'inventory_movements')
        self.movements = []
        for i, p in enumerate(self.products):
            p.stock_quantity = self.stock[i]
        Product.objects.bulk_update(self.products, ['stock_quantity', 'updated_at'], batch_size=BATCH)
        self.counts['products_out_of_stock'] = sum(1 for i in self.stock if self.stock[i] == 0)
        self.counts['products_low_stock'] = sum(1 for i in self.stock if 0 < self.stock[i] <= self.reorder[i])

    def reset_sequences(self):
        models = (Account, Profile, Address, Product, InventoryMovement, Promotion, PriceChange, Order,
                  OrderItem, Payment, Refund, RefundItem, RefundEvent, DuplicateRefundFlag, SupportMessage)
        with connection.cursor() as cursor:
            for sql in connection.ops.sequence_reset_sql(no_style(), models):
                cursor.execute(sql)

    def _example_customer(self):
        """A customer login whose screens have something to show: delivered orders, a refund
        history and, when the data has one, a delivered order still inside the return window
        with no refund yet (so a refund can be tried). Lowest username wins, for repeatability."""
        delivered = Order.Status.DELIVERED
        base = (Account.objects.filter(account_type=ROLE_CUSTOMER, refunds__isnull=False)
                .filter(orders__status=delivered))
        recent = base.filter(orders__status=delivered, orders__refunds__isnull=True,
                             orders__delivered_at__gte=self.now - timedelta(days=RETURN_WINDOW_DAYS - 3))
        for qs in (recent, base):
            username = qs.order_by('username').values_list('username', flat=True).first()
            if username:
                return username
        return None

    def summary(self):
        example = self._example_customer()
        if example:
            self.sample_logins['customer'] = example
        return {'orders_by_status': dict(sorted(self.order_status.items())),
                'refunds_by_status': dict(sorted(self.refund_status.items())),
                'sample_logins': self.sample_logins}
