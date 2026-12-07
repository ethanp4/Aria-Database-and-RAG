from decimal import Decimal
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.urls import reverse
from django.contrib.auth.hashers import check_password
from django.core.management import CommandError, call_command

from accounts.models import Account
from orders.models import Carrier
from .models import AppendOnlyError, Category, InventoryMovement, PriceChange, Product

# create_sample_data: customers and staff/admins never share a password (as in seed_business)
SAMPLE_PASSWORDS = {'password': 'Reef-Lantern-2048', 'staff_password': 'Kelp-Harbour-7731'}


class DashboardTests(TestCase):
    def test_dashboard_displays_database_counts(self):
        account = Account.objects.create(
            username='sample-customer',
            password_hash='hash',
            account_type='admin',
        )
        Product.objects.create(
            sku='SAMPLE-1',
            name='Sample product',
            unit_price='12.50',
        )
        session = self.client.session
        session['account_id'] = account.account_id
        session.save()

        response = self.client.get(reverse('products:dashboard'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['account_count'], 1)
        self.assertEqual(response.context['product_count'], 1)
        self.assertContains(response, 'Sample product')


class DashboardPaginationTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(name='Gear')
        for i in range(45):
            Product.objects.create(
                sku=f'P-{i:02d}', name=f'Product {i:02d}', unit_price='10.00', category=self.category,
            )
        for i in range(25):
            Category.objects.create(name=f'Category {i:02d}')
        self.log_in('admin')

    def log_in(self, account_type):
        account = Account.objects.create(
            username=f'dash-{account_type}', password_hash='hash', account_type=account_type,
        )
        session = self.client.session
        session['account_id'] = account.account_id
        session.save()

    def test_products_are_paginated_20_per_page(self):
        response = self.client.get(reverse('products:dashboard'))

        page_obj = response.context['product_pages']['page_obj']
        self.assertEqual(len(response.context['products']), 20)
        self.assertEqual(page_obj.paginator.num_pages, 3)
        self.assertEqual(response.context['product_count'], 45)
        self.assertContains(response, 'Product 00')
        self.assertNotContains(response, 'Product 20')

    def test_last_product_page_shows_remaining_products(self):
        response = self.client.get(reverse('products:dashboard'), {'products_page': 3})

        names = [p.name for p in response.context['products']]
        self.assertEqual(names, [f'Product {i}' for i in range(40, 45)])

    def test_tables_page_independently(self):
        response = self.client.get(
            reverse('products:dashboard'), {'products_page': 2, 'categories_page': 3},
        )

        self.assertEqual(response.context['product_pages']['page_obj'].number, 2)
        self.assertEqual(response.context['category_pages']['page_obj'].number, 3)
        # 26 categories in total (Gear + 25), so page 3 holds the last 6
        self.assertEqual(len(response.context['categories']), 6)
        self.assertEqual(response.context['category_count'], 26)

    def test_page_links_keep_other_tables_page(self):
        response = self.client.get(
            reverse('products:dashboard'), {'products_page': 2, 'categories_page': 3},
        )

        self.assertContains(response, 'href="?categories_page=3&amp;products_page=3#products-heading"')
        self.assertContains(response, 'href="?products_page=2&amp;categories_page=2#categories"')

    def test_invalid_or_out_of_range_page_falls_back(self):
        not_a_number = self.client.get(reverse('products:dashboard'), {'products_page': 'abc'})
        too_high = self.client.get(reverse('products:dashboard'), {'products_page': 999})

        self.assertEqual(not_a_number.context['product_pages']['page_obj'].number, 1)
        self.assertEqual(too_high.context['product_pages']['page_obj'].number, 3)

    def test_single_page_table_has_no_pager(self):
        response = self.client.get(reverse('products:dashboard'))

        self.assertNotContains(response, 'aria-label="Profile pages"')
        self.assertContains(response, 'aria-label="Product pages"')

    def test_paginated_dashboard_still_admin_only(self):
        for account_type in ('user', 'staff'):
            self.log_in(account_type)
            response = self.client.get(
                reverse('products:dashboard'), {'products_page': 2, 'products_sort': '-price'},
            )
            self.assertEqual(response.status_code, 403)

    def names(self, response, table='products'):
        return [obj.name for obj in response.context[table]]

    def test_products_sort_by_price_both_directions(self):
        Product.objects.filter(sku='P-07').update(unit_price='99.00')
        Product.objects.filter(sku='P-03').update(unit_price='1.00')

        cheapest = self.client.get(reverse('products:dashboard'), {'products_sort': 'price'})
        priciest = self.client.get(reverse('products:dashboard'), {'products_sort': '-price'})

        self.assertEqual(self.names(cheapest)[0], 'Product 03')
        self.assertEqual(self.names(priciest)[0], 'Product 07')

    def test_sort_is_applied_across_pages(self):
        first = self.client.get(reverse('products:dashboard'), {'products_sort': '-name'})
        last = self.client.get(
            reverse('products:dashboard'), {'products_sort': '-name', 'products_page': 3},
        )

        self.assertEqual(self.names(first)[0], 'Product 44')
        self.assertEqual(self.names(last), [f'Product {i:02d}' for i in range(4, -1, -1)])

    def test_unknown_sort_falls_back_to_default(self):
        response = self.client.get(
            reverse('products:dashboard'), {'products_sort': 'password_hash'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.names(response)[0], 'Product 00')

    def test_header_link_toggles_direction_and_resets_page(self):
        response = self.client.get(
            reverse('products:dashboard'),
            {'products_sort': 'price', 'products_page': 2, 'categories_page': 3},
        )

        price = response.context['product_pages']['sort_links']['price']
        stock = response.context['product_pages']['sort_links']['stock']
        self.assertEqual(price['direction'], 'asc')
        self.assertIn('products_sort=-price', price['url'])
        self.assertNotIn('products_page', price['url'])
        self.assertIn('categories_page=3', price['url'])
        self.assertIsNone(stock['direction'])
        self.assertContains(response, 'aria-sort="ascending"')

    def test_tables_sort_independently(self):
        response = self.client.get(
            reverse('products:dashboard'), {'products_sort': '-name', 'categories_sort': '-name'},
        )

        self.assertEqual(self.names(response)[0], 'Product 44')
        self.assertEqual(self.names(response, 'categories')[0], 'Gear')
        # page links for categories keep the products sort
        self.assertIn('products_sort=-name', response.context['category_pages']['query_string'])

    def test_categories_sort_by_product_count(self):
        response = self.client.get(reverse('products:dashboard'), {'categories_sort': '-products'})

        self.assertEqual(self.names(response, 'categories')[0], 'Gear')

    def test_movements_default_to_newest_first(self):
        product = Product.objects.get(sku='P-00')
        InventoryMovement.objects.create(product=product, change_qty=5, reason=InventoryMovement.Reason.RESTOCK)
        newest = InventoryMovement.objects.create(product=product, change_qty=-1, reason=InventoryMovement.Reason.ADJUSTMENT)

        response = self.client.get(reverse('products:dashboard'))

        self.assertEqual(response.context['inventory_movements'][0].pk, newest.pk)
        self.assertEqual(response.context['movement_pages']['sort_links']['date']['direction'], 'desc')


class BrowseViewTests(TestCase):
    def setUp(self):
        self.drinkware = Category.objects.create(name='Drinkware')
        self.stationery = Category.objects.create(name='Stationery')
        Product.objects.create(
            sku='MUG-01',
            name='Ceramic mug',
            description='A reusable coffee cup.',
            category=self.drinkware,
            unit_price='12.50',
            stock_quantity=5,
        )
        Product.objects.create(
            sku='NOTE-01',
            name='Notebook',
            description='A lined paper notebook.',
            category=self.stationery,
            unit_price='5.00',
            stock_quantity=0,
        )
        Product.objects.create(
            sku='MUG-02',
            name='Travel mug',
            description='An insulated travel cup.',
            category=self.drinkware,
            unit_price='25.00',
            stock_quantity=4,
            is_active=False,
        )

    def test_browse_search_and_filters_narrow_active_products(self):
        response = self.client.get(reverse('products:browse'), {
            'q': 'mug',
            'category': self.drinkware.pk,
            'min_price': '10',
            'max_price': '20',
            'in_stock': 'on',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['result_count'], 1)
        self.assertQuerySetEqual(
            response.context['products'],
            ['Ceramic mug'],
            transform=lambda product: product.name,
        )

    def test_browse_excludes_inactive_products_and_shows_empty_result(self):
        response = self.client.get(reverse('products:browse'), {'q': 'Travel mug'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['result_count'], 0)
        # D-12 search no results
        self.assertContains(response, 'No results for &ldquo;Travel mug&rdquo;')

    def test_browse_rejects_minimum_price_above_maximum(self):
        response = self.client.get(reverse('products:browse'), {
            'min_price': '20',
            'max_price': '10',
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Maximum price must be at least the minimum price.')

    def test_browse_paginates_and_preserves_filters_and_page_size(self):
        for index in range(25):
            Product.objects.create(
                sku=f'PAGE-{index:02d}',
                name=f'Page product {index:02d}',
                category=self.drinkware,
                unit_price='10.00',
                stock_quantity=1,
            )

        response = self.client.get(reverse('products:browse'), {
            'category': self.drinkware.pk,
            'per_page': '20',
        })

        self.assertEqual(response.context['result_count'], 26)
        self.assertEqual(len(response.context['products']), 20)
        self.assertTrue(response.context['page_obj'].has_next())
        self.assertContains(response, f'category={self.drinkware.pk}&amp;per_page=20&amp;page=2')

        second_page = self.client.get(reverse('products:browse'), {
            'category': self.drinkware.pk,
            'per_page': '20',
            'page': '2',
        })

        self.assertEqual(len(second_page.context['products']), 6)
        self.assertEqual(second_page.context['page_obj'].number, 2)

    def test_browse_supports_50_and_100_results_per_page(self):
        for index in range(105):
            Product.objects.create(
                sku=f'BULK-{index:03d}',
                name=f'Bulk product {index:03d}',
                category=self.drinkware,
                unit_price='10.00',
                stock_quantity=1,
            )

        for page_size, expected_count in [('50', 50), ('100', 100)]:
            with self.subTest(page_size=page_size):
                response = self.client.get(
                    reverse('products:browse'),
                    {'per_page': page_size},
                )
                self.assertEqual(len(response.context['products']), expected_count)

    def test_browse_defaults_to_20_results_per_page(self):
        response = self.client.get(reverse('products:browse'))

        self.assertEqual(response.context['filter_form']['per_page'].value(), '20')


class SampleDataCommandTests(TestCase):
    def test_seed_command_creates_requested_sample_data_idempotently(self):
        call_command('create_sample_data', verbosity=0, **SAMPLE_PASSWORDS)

        self.assertEqual(Account.objects.count(), 10)
        self.assertEqual(Account.objects.filter(profile__isnull=False).count(), 10)
        self.assertEqual(Category.objects.count(), 6)
        self.assertEqual(Product.objects.count(), 217)
        self.assertEqual(
            Product.objects.filter(category__isnull=False).count(),
            217,
        )
        self.assertEqual(
            Account.objects.filter(account_type='admin').count(),
            1,
        )

        call_command('create_sample_data', verbosity=0, **SAMPLE_PASSWORDS)

        self.assertEqual(Account.objects.count(), 10)
        self.assertEqual(Account.objects.filter(profile__isnull=False).count(), 10)
        self.assertEqual(Category.objects.count(), 6)
        self.assertEqual(Product.objects.count(), 217)

    def test_staff_and_customers_get_separate_passwords(self):
        call_command('create_sample_data', verbosity=0, **SAMPLE_PASSWORDS)
        admin = Account.objects.get(account_type='admin')
        customer = Account.objects.filter(account_type='user').first()
        self.assertTrue(check_password('Kelp-Harbour-7731', admin.password_hash))
        self.assertFalse(check_password('Reef-Lantern-2048', admin.password_hash))
        self.assertTrue(check_password('Reef-Lantern-2048', customer.password_hash))

    def test_staff_password_is_required_different_and_strong(self):
        for kwargs, message in (
            ({'password': 'Reef-Lantern-2048'}, '--staff-password'),
            ({'password': 'Reef-Lantern-2048', 'staff_password': 'Reef-Lantern-2048'}, 'differ'),
            ({'password': 'Reef-Lantern-2048', 'staff_password': 'aaaa'}, 'too weak'),
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesMessage(CommandError, message):
                    call_command('create_sample_data', verbosity=0, **kwargs)
        self.assertEqual(Account.objects.count(), 0)

    def test_sized_families_follow_the_ask_aria_convention(self):
        # assistant/catalogue.py: one SKU per size, shared attributes['family'] and size chart
        from assistant import catalogue
        call_command('create_sample_data', verbosity=0, **SAMPLE_PASSWORDS)
        for slug, sizes in (('pacific-7mm-wetsuit', ['S', 'M', 'MT', 'L', 'XL']),
                            ('coastal-5mm-wetsuit', ['S', 'M', 'MT', 'L', 'XL']),
                            ('reef-jacket-bcd', ['XS', 'S', 'M', 'L', 'XL'])):
            with self.subTest(family=slug):
                members = catalogue.family_members(slug)
                self.assertEqual([catalogue.size_of(p) for p in members], sizes)
                chart = members[0].size_chart
                self.assertTrue(all(p.size_chart == chart for p in members))
                self.assertEqual([row['size'] for row in chart], sizes)
        mt = catalogue.sku_for_size('pacific-7mm-wetsuit', 'MT')
        self.assertEqual(mt.name, 'Pacific 7 mm wetsuit — MT')
        self.assertEqual(catalogue.match_size(mt.size_chart, {'height_cm': 178, 'weight_kg': 75}).size, 'MT')
        self.assertEqual(Product.objects.get(sku='REG-001').attributes['connection'], 'DIN')
        self.assertEqual(Product.objects.get(sku='REG-004').attributes['connection'], 'yoke')


class SampleDataCarrierTests(TestCase):
    def test_sample_data_creates_carriers_idempotently(self):
        call_command('create_sample_data', verbosity=0, **SAMPLE_PASSWORDS)
        names = {'Canada Post', 'Purolator', 'UPS', 'FedEx'}
        self.assertEqual(set(Carrier.objects.values_list('name', flat=True)), names)
        for carrier in Carrier.objects.all():
            self.assertIn('{tracking_number}', carrier.tracking_url_template)
        call_command('create_sample_data', verbosity=0, **SAMPLE_PASSWORDS)
        self.assertEqual(Carrier.objects.count(), 4)


# records every SQL statement run on the default connection (the test client's
# request_started signal clears connection.queries, so CaptureQueriesContext sees nothing)
class RecordSQL:
    def __init__(self):
        self.statements = []

    def __call__(self, execute, sql, params, many, context):
        self.statements.append(sql)
        return execute(sql, params, many, context)

    def __enter__(self):
        self._wrapper = connection.execute_wrapper(self)
        self._wrapper.__enter__()
        return self

    def __exit__(self, *exc):
        return self._wrapper.__exit__(*exc)


class ProductManagementTests(TestCase):
    def setUp(self):
        account = Account.objects.create(
            username='product-admin',
            password_hash='hash',
            account_type='admin',
        )
        session = self.client.session
        session['account_id'] = account.account_id
        session.save()

    def product_data(self, **overrides):
        data = {
            'sku': 'MUG-01',
            'name': 'Ceramic mug',
            'description': 'A sturdy mug.',
            'category': '',
            'unit_price': '12.50',
            'currency': 'CAD',
            'stock_quantity': '8',
            'reorder_level': '3',
            'is_active': 'on',
            'original_price': '12.50',  # edit only: the price the page was rendered with
        }
        data.update(overrides)
        return data

    def test_create_product(self):
        response = self.client.post(
            reverse('products:product_create'),
            self.product_data(),
        )

        self.assertRedirects(response, reverse('products:staff_list'))
        self.assertTrue(Product.objects.filter(sku='MUG-01').exists())

    def test_edit_product(self):
        product = Product.objects.create(
            sku='MUG-01',
            name='Ceramic mug',
            unit_price='12.50',
        )

        response = self.client.post(
            reverse('products:product_edit', args=[product.product_id]),
            self.product_data(
                name='Updated mug',
                sku='MUG-02',
                stock_quantity='8',
                original_stock='0',
                inventory_reason='RESTOCK',
            ),
        )

        self.assertRedirects(response, reverse('products:staff_list'))
        product.refresh_from_db()
        self.assertEqual(product.name, 'Updated mug')
        self.assertEqual(product.sku, 'MUG-02')

    def test_price_edit_writes_price_change_audit_row(self):
        product = Product.objects.create(sku='MUG-01', name='Ceramic mug', unit_price='12.50', stock_quantity=8)
        response = self.client.post(
            reverse('products:product_edit', args=[product.product_id]),
            self.product_data(unit_price='14.00', original_stock='8'),
        )
        self.assertRedirects(response, reverse('products:staff_list'))
        change = PriceChange.objects.get(product=product)
        self.assertEqual((change.old_price, change.new_price), (Decimal('12.50'), Decimal('14.00')))
        self.assertEqual(change.source, PriceChange.Source.PRODUCT_EDIT)
        self.assertEqual(change.changed_by.username, 'product-admin')

    def test_edit_without_price_change_writes_no_audit_row(self):
        product = Product.objects.create(sku='MUG-01', name='Ceramic mug', unit_price='12.50', stock_quantity=8)
        self.client.post(reverse('products:product_edit', args=[product.product_id]),
                         self.product_data(name='Renamed mug', original_stock='8'))
        self.assertFalse(PriceChange.objects.exists())

    def test_price_change_rows_are_append_only(self):
        product = Product.objects.create(sku='MUG-01', name='Ceramic mug', unit_price='12.50', stock_quantity=8)
        self.client.post(reverse('products:product_edit', args=[product.product_id]),
                         self.product_data(unit_price='14.00', original_stock='8'))
        change = PriceChange.objects.get()
        change.new_price = Decimal('1.00')
        with self.assertRaises(AppendOnlyError):
            change.save()
        with self.assertRaises(AppendOnlyError):
            change.delete()

    def test_stock_change_creates_inventory_movement(self):
        product = Product.objects.create(
            sku='MUG-01',
            name='Ceramic mug',
            unit_price='12.50',
            stock_quantity=8,
        )

        response = self.client.post(
            reverse('products:product_edit', args=[product.product_id]),
            self.product_data(stock_quantity='13', original_stock='8',
                              inventory_reason='RESTOCK'),
        )

        self.assertRedirects(response, reverse('products:staff_list'))
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 13)
        movement = InventoryMovement.objects.get(product=product)
        self.assertEqual(movement.change_qty, 5)
        self.assertEqual(movement.reason, InventoryMovement.Reason.RESTOCK)

    def test_stock_change_requires_reason(self):
        product = Product.objects.create(
            sku='MUG-01',
            name='Ceramic mug',
            unit_price='12.50',
            stock_quantity=8,
        )

        response = self.client.post(
            reverse('products:product_edit', args=[product.product_id]),
            self.product_data(stock_quantity='13', original_stock='8'),
        )

        self.assertEqual(response.status_code, 200)
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 8)
        self.assertFalse(InventoryMovement.objects.exists())

    def test_edit_without_stock_change_does_not_create_movement(self):
        product = Product.objects.create(
            sku='MUG-01',
            name='Ceramic mug',
            unit_price='12.50',
            stock_quantity=8,
        )

        response = self.client.post(
            reverse('products:product_edit', args=[product.product_id]),
            self.product_data(name='Updated mug', original_stock='8'),
        )

        self.assertRedirects(response, reverse('products:staff_list'))
        self.assertFalse(InventoryMovement.objects.exists())

    def make_mug(self, stock=8):
        return Product.objects.create(
            sku='MUG-01', name='Ceramic mug', unit_price='12.50', stock_quantity=stock)

    def test_edit_page_carries_stock_seen_when_rendered(self):
        product = self.make_mug(stock=8)

        response = self.client.get(
            reverse('products:product_edit', args=[product.product_id]))

        self.assertEqual(response.context['form']['original_stock'].value(), 8)
        self.assertContains(response, 'name="original_stock"')

    # admin opened the page at 10, then checkout sold 2: the stale form must not restore them
    def test_stale_original_stock_is_rejected_without_changes(self):
        product = self.make_mug(stock=8)

        response = self.client.post(
            reverse('products:product_edit', args=[product.product_id]),
            self.product_data(name='Renamed', stock_quantity='15', original_stock='10',
                              inventory_reason='RESTOCK'),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, 'Stock changed since you opened this page (now 8). Review and save again.')
        form = response.context['form']
        self.assertEqual(str(form['stock_quantity'].value()), '8')
        self.assertEqual(str(form['original_stock'].value()), '8')
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 8)
        self.assertEqual(product.name, 'Ceramic mug')
        self.assertFalse(InventoryMovement.objects.exists())

    # B-I2: admin opened the edit page at 12.50, then Set price made it 9.99: saving must not revert it
    def test_stale_original_price_is_rejected_without_changes(self):
        product = self.make_mug(stock=8)
        Product.objects.filter(pk=product.pk).update(unit_price='9.99')

        response = self.client.post(
            reverse('products:product_edit', args=[product.product_id]),
            self.product_data(name='Renamed', original_stock='8'),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, 'The price changed since you opened this page (now 9.99). Review and save again.')
        form = response.context['form']
        self.assertEqual(str(form['unit_price'].value()), '9.99')
        self.assertEqual(str(form['original_price'].value()), '9.99')
        product.refresh_from_db()
        self.assertEqual((str(product.unit_price), product.name), ('9.99', 'Ceramic mug'))
        self.assertFalse(PriceChange.objects.exists())

    def test_edit_page_carries_price_seen_when_rendered(self):
        product = self.make_mug(stock=8)
        response = self.client.get(reverse('products:product_edit', args=[product.product_id]))
        self.assertContains(response, 'name="original_price"')
        self.assertEqual(str(response.context['form']['original_price'].value()), '12.50')

    def test_currency_is_read_only(self):
        # B-M9: multicurrency is out of scope; a posted currency is ignored on create and edit
        self.client.post(reverse('products:product_create'), self.product_data(currency='USD'))
        product = Product.objects.get(sku='MUG-01')
        self.assertEqual(product.currency, 'CAD')
        r = self.client.post(reverse('products:product_edit', args=[product.product_id]),
                             self.product_data(currency='USD', original_stock='8'))
        self.assertRedirects(r, reverse('products:staff_list'))
        product.refresh_from_db()
        self.assertEqual(product.currency, 'CAD')

    def test_size_chart_rows_may_list_their_keys_in_any_order(self):
        # B-M8
        product = self.make_mug(stock=8)
        chart = '[{"size": "M", "eu": "40-41"}, {"eu": "42-43", "size": "L"}]'
        r = self.client.post(reverse('products:product_edit', args=[product.product_id]),
                             self.product_data(size_chart=chart, original_stock='8'))
        self.assertRedirects(r, reverse('products:staff_list'))
        product.refresh_from_db()
        self.assertEqual(len(product.size_chart), 2)

    def test_edit_without_original_stock_is_rejected(self):
        product = self.make_mug(stock=8)

        response = self.client.post(
            reverse('products:product_edit', args=[product.product_id]),
            self.product_data(stock_quantity='15', inventory_reason='RESTOCK'),
        )

        self.assertEqual(response.status_code, 200)
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 8)
        self.assertFalse(InventoryMovement.objects.exists())

    def test_edit_locks_the_product_row_and_writes_movement(self):
        product = self.make_mug(stock=8)

        with RecordSQL() as queries:
            response = self.client.post(
                reverse('products:product_edit', args=[product.product_id]),
                self.product_data(stock_quantity='5', original_stock='8',
                                  inventory_reason='ADJUSTMENT'),
            )

        self.assertRedirects(response, reverse('products:staff_list'))
        self.assertTrue(any('FOR UPDATE' in sql and '"products"' in sql
                            for sql in queries.statements))
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 5)
        movement = InventoryMovement.objects.get(product=product)
        self.assertEqual(movement.change_qty, -3)
        self.assertEqual(movement.reason, InventoryMovement.Reason.ADJUSTMENT)

    def test_price_only_edit_leaves_stock_alone(self):
        product = self.make_mug(stock=8)

        with RecordSQL() as queries:
            response = self.client.post(
                reverse('products:product_edit', args=[product.product_id]),
                self.product_data(unit_price='14.00', original_stock='8'),
            )

        self.assertRedirects(response, reverse('products:staff_list'))
        updates = [sql for sql in queries.statements
                   if sql.startswith('UPDATE "products"')]
        self.assertEqual(len(updates), 1)
        self.assertNotIn('"stock_quantity"', updates[0])
        product.refresh_from_db()
        self.assertEqual(str(product.unit_price), '14.00')
        self.assertEqual(product.stock_quantity, 8)
        self.assertFalse(InventoryMovement.objects.exists())


class ProductStockConstraintTests(TestCase):
    def test_negative_stock_is_rejected_by_the_database(self):
        product = Product.objects.create(sku='MUG-01', name='Ceramic mug', unit_price='12.50')
        product.stock_quantity = -1
        with self.assertRaises(IntegrityError), transaction.atomic():
            product.save()


class ProductPermissionTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(name='Fins')
        self.product = Product.objects.create(
            sku='FIN-01',
            name='Paddle fins',
            unit_price='99.00',
            stock_quantity=4,
        )
        self.admin_urls = [
            reverse('products:dashboard'),
            reverse('products:product_create'),
            reverse('products:product_edit', args=[self.product.product_id]),
            reverse('products:category_create'),
            reverse('products:category_edit', args=[self.category.category_id]),
        ]

    def log_in(self, account_type):
        account = Account.objects.create(
            username=f'{account_type}-account',
            password_hash='hash',
            account_type=account_type,
        )
        session = self.client.session
        session['account_id'] = account.account_id
        session.save()

    def post_data(self):
        return {
            'sku': 'HACK-01',
            'name': 'Hacked',
            'unit_price': '0.01',
            'currency': 'CAD',
            'stock_quantity': '999',
            'reorder_level': '1',
            'inventory_reason': 'ADJUSTMENT',
            'description': '',
        }

    def assert_nothing_changed(self):
        self.product.refresh_from_db()
        self.category.refresh_from_db()
        self.assertEqual(self.product.name, 'Paddle fins')
        self.assertEqual(self.product.stock_quantity, 4)
        self.assertEqual(self.category.name, 'Fins')
        self.assertEqual(Product.objects.count(), 1)
        self.assertEqual(Category.objects.count(), 1)
        self.assertFalse(InventoryMovement.objects.exists())

    def test_anonymous_redirected_to_login_and_nothing_saved(self):
        for url in self.admin_urls:
            with self.subTest(url=url):
                self.assertRedirects(
                    self.client.get(url),
                    reverse('accounts:login'),
                )
                self.assertRedirects(
                    self.client.post(url, self.post_data()),
                    reverse('accounts:login'),
                )
        self.assert_nothing_changed()

    def test_customer_gets_403_on_product_and_category_pages(self):
        self.log_in('user')
        for url in self.admin_urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(self.client.post(url, self.post_data()).status_code, 403)
        self.assert_nothing_changed()

    def test_staff_gets_403_on_product_and_category_pages(self):
        self.log_in('staff')
        for url in self.admin_urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(self.client.post(url, self.post_data()).status_code, 403)
        self.assert_nothing_changed()

    def test_browse_stays_public(self):
        self.assertEqual(self.client.get(reverse('products:browse')).status_code, 200)


class CategoryManagementTests(TestCase):
    def setUp(self):
        account = Account.objects.create(
            username='category-admin',
            password_hash='hash',
            account_type='admin',
        )
        session = self.client.session
        session['account_id'] = account.account_id
        session.save()

    def test_category_creation_returns_to_product_form_with_category_selected(self):
        response = self.client.post(
            reverse('products:category_create'),
            {'name': 'Drinkware', 'description': 'Cups and bottles.'},
        )

        category = Category.objects.get(name='Drinkware')
        self.assertRedirects(
            response,
            f"{reverse('products:product_create')}?category={category.pk}",
        )
        product_response = self.client.get(response.url)
        self.assertContains(product_response, 'Drinkware')
        self.assertContains(
            product_response,
            f'<option value="{category.pk}" selected>Drinkware (0 items)</option>',
            html=True,
        )

    def test_unsafe_next_never_reaches_a_link(self):
        # H3: ?next= is reflected into the Go back / Cancel links; only same-site paths are kept
        category = Category.objects.create(name='Masks')
        for url in (reverse('products:category_create'),
                    reverse('products:category_edit', args=[category.category_id])):
            for bad in ('javascript:alert(document.cookie)', 'JaVaScRiPt:alert(1)',
                        '//evil.example/x', 'https://evil.example/', 'data:text/html,hi'):
                with self.subTest(url=url, next=bad):
                    html = self.client.get(url, {'next': bad}).content.decode()
                    self.assertNotIn('evil.example', html)
                    self.assertNotIn('alert(', html)
                    self.assertNotIn('data:text', html)
                    self.assertIn(f'href="{reverse("products:dashboard")}"', html)

    def test_same_site_next_is_kept(self):
        back = reverse('products:product_create') + '?category=3'
        response = self.client.get(reverse('products:category_create'), {'next': back})
        self.assertContains(response, f'href="{back}"', count=2)

    def test_duplicate_category_name_is_rejected(self):
        Category.objects.create(name='Drinkware')

        response = self.client.post(
            reverse('products:category_create'),
            {'name': 'Drinkware', 'description': ''},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Category.objects.count(), 1)
        self.assertContains(response, 'already exists')


class StorefrontProductTests(TestCase):
    """Product detail photo/sizes/stock badge, sale price, no cost; D-12 search no results."""
    def setUp(self):
        from django.core.cache import cache
        from accounts.models import ROLE_ADMIN
        cache.clear()  # popular-product ids are cached
        self.fins = Category.objects.create(name='Fins')
        self.product = Product.objects.create(
            sku='FIN-9', name='Reef fins', category=self.fins, unit_price='100.00', cost='37.13',
            stock_quantity=3, image='img/photos/fins.png',
            size_chart=[{'size': 'S', 'eu': '38-39'}, {'size': 'M', 'eu': '40-41'}],
            attributes={'blade': 'Polymer'})
        self.admin = Account.objects.create(username='ada', password_hash='x', account_type=ROLE_ADMIN)

    def detail(self):
        return self.client.get(reverse('products:detail', args=[self.product.pk]))

    def test_detail_shows_photo_sizes_stock_and_never_cost(self):
        r = self.detail()
        self.assertContains(r, '/static/img/photos/fins.png')
        self.assertContains(r, 'Only 3 left')
        self.assertContains(r, '38-39')
        self.assertContains(r, 'Polymer')
        self.assertNotContains(r, '37.13')

    def test_stock_badge_states(self):
        for qty, label in ((50, 'In stock'), (0, 'Out of stock')):
            with self.subTest(qty=qty):
                Product.objects.filter(pk=self.product.pk).update(stock_quantity=qty)
                self.assertContains(self.detail(), label)

    def test_product_without_photo_gets_a_placeholder(self):
        Product.objects.filter(pk=self.product.pk).update(image='')
        r = self.detail()
        self.assertNotContains(r, '/static/img/photos/fins.png')
        self.assertEqual(r.status_code, 200)

    def test_sale_price_with_original_struck_through(self):
        from django.utils import timezone
        from datetime import timedelta
        from products.models import Promotion
        promo = Promotion.objects.create(name='Fin week', percent_off=20, created_by=self.admin,
                                         starts_at=timezone.now() - timedelta(days=1),
                                         ends_at=timezone.now() + timedelta(days=1))
        promo.products.add(self.product)
        for url in (reverse('products:detail', args=[self.product.pk]), reverse('products:browse')):
            with self.subTest(url=url):
                r = self.client.get(url)
                self.assertContains(r, '80.00')
                self.assertContains(r, 'class="sf-was"')
                self.assertContains(r, '100.00')

    def test_search_without_results_offers_categories_contact_and_popular(self):
        r = self.client.get(reverse('products:browse'), {'q': 'snorkel vest'})
        self.assertContains(r, 'No results for &ldquo;snorkel vest&rdquo;')
        self.assertContains(r, reverse('core:contact'))
        self.assertContains(r, 'Popular with divers this week')
        self.assertContains(r, 'Reef fins')

    def test_product_form_uses_the_figma_labels(self):
        from .forms import ProductForm
        form = ProductForm()
        self.assertEqual((form['sku'].label, form['reorder_level'].label, form['is_active'].label),
                         ('SKU', 'Reorder point', 'Show in shop'))

    def test_search_without_results_shows_the_category_chips_once(self):
        # Figma D/M-12: only the suggestion chips under "No results"; the filter row would repeat them
        r = self.client.get(reverse('products:browse'), {'q': 'snorkel vest'})
        self.assertNotContains(r, 'aria-label="Shop by category"')
        r = self.client.get(reverse('products:browse'), {'q': 'fins'})
        self.assertContains(r, 'aria-label="Shop by category"')


class SampleDataImageTests(TestCase):
    def test_sample_products_get_photos_that_exist(self):
        from pathlib import Path
        from django.conf import settings
        call_command('create_sample_data', verbosity=0, **SAMPLE_PASSWORDS)
        images = set(Product.objects.exclude(image='').values_list('image', flat=True))
        self.assertTrue(images)
        static_root = Path(settings.BASE_DIR) / 'static'
        for image in images:
            with self.subTest(image=image):
                self.assertTrue((static_root / image).is_file())


class PopularProductsCacheTests(TestCase):
    """The 7-day sales aggregate is cached; products are still read fresh (active, price)."""
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.addCleanup(cache.clear)
        cat = Category.objects.create(name='Fins')
        self.a = Product.objects.create(sku='FIN-A', name='Fin A', category=cat, unit_price='10.00',
                                        stock_quantity=5, image='img/photos/fins.png')
        # both photographed, so the order is by units sold (see PopularRankingTests for photos first)
        self.b = Product.objects.create(sku='FIN-B', name='Fin B', category=cat, unit_price='10.00',
                                        stock_quantity=5, image='img/photos/fins.png')
        from orders.tests.test_models import make_order
        from orders.tests.test_views import confirm
        from orders.models import OrderItem
        order = confirm(make_order())
        for product, qty in ((self.a, 1), (self.b, 3)):
            OrderItem.objects.create(order=order, product=product, quantity=qty,
                                     unit_price='10.00', line_total='10.00')

    def test_second_call_runs_no_aggregate_and_skips_deactivated_products(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from products.display import popular_products
        with CaptureQueriesContext(connection) as first:
            self.assertEqual([p.pk for p in popular_products(2)], [self.b.pk, self.a.pk])
        self.assertTrue(any('SUM(' in q['sql'].upper() for q in first.captured_queries))
        Product.objects.filter(pk=self.b.pk).update(is_active=False)
        with CaptureQueriesContext(connection) as second:
            self.assertEqual([p.pk for p in popular_products(2)], [self.a.pk])
        self.assertFalse(any('SUM(' in q['sql'].upper() or 'order_items' in q['sql']
                             for q in second.captured_queries))
        # products + promotions only
        self.assertEqual(len(second.captured_queries), 2)

    def _aggregates(self, call):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as ctx:
            result = [p.pk for p in call()]
        return result, sum(1 for q in ctx.captured_queries if 'order_items' in q['sql'])

    def test_expired_list_is_served_stale_while_another_worker_rebuilds(self):
        """B-M10: when the list goes stale only the worker holding the short rebuild lock runs the
        aggregate; the others keep serving the stale list instead of all rebuilding at once."""
        from datetime import timedelta
        from unittest import mock

        from django.core.cache import cache
        from django.utils import timezone
        from products import display
        self.assertEqual(self._aggregates(lambda: display.popular_products(2)), ([self.b.pk, self.a.pk], 1))
        later = timezone.now() + timedelta(seconds=display.POPULAR_CACHE_SECONDS + 1)
        lock = display._popular_cache_key(2, 7) + ':rebuild'
        with mock.patch('django.utils.timezone.now', return_value=later):
            self.assertTrue(cache.add(lock, 'other worker', 60))   # another worker is rebuilding
            Product.objects.filter(pk=self.b.pk).update(is_active=False)
            # stale ids, read fresh (b deactivated), and no aggregate
            self.assertEqual(self._aggregates(lambda: display.popular_products(2)), ([self.a.pk], 0))
            cache.delete(lock)
            # lock free: this worker rebuilds once, then the list is fresh again
            self.assertEqual(self._aggregates(lambda: display.popular_products(2))[1], 1)
            self.assertIsNone(cache.get(lock))
            self.assertEqual(self._aggregates(lambda: display.popular_products(2))[1], 0)

    def test_cold_cache_builds_even_while_another_worker_rebuilds(self):
        """With no stale list to serve the caller builds it itself (only a cold cache can pile on)."""
        from django.core.cache import cache
        from products import display
        lock = display._popular_cache_key(2, 7) + ':rebuild'
        cache.add(lock, 'other worker', 60)
        self.assertEqual(self._aggregates(lambda: display.popular_products(2)), ([self.b.pk, self.a.pk], 1))
        self.assertEqual(cache.get(lock), 'other worker')   # not ours: left alone

    def test_a_lock_taken_over_after_expiry_is_not_released_by_the_old_holder(self):
        from django.core.cache import cache
        from products import display
        key = 'test:stale-while-rebuild'

        def slow_build():   # our lock expired mid-build and another worker took it
            cache.set(key + ':rebuild', 'newer worker', 60)
            return ['value']
        self.assertEqual(display.cached_stale_while_rebuild(key, slow_build, 60), ['value'])
        self.assertEqual(cache.get(key + ':rebuild'), 'newer worker')

    def test_a_failed_rebuild_releases_the_lock(self):
        from unittest import mock

        from django.core.cache import cache
        from products import display
        with mock.patch.object(display, '_popular_ids', side_effect=RuntimeError('db down')):
            with self.assertRaises(RuntimeError):
                display.popular_products(2)
        self.assertIsNone(cache.get(display._popular_cache_key(2, 7) + ':rebuild'))
        self.assertEqual(self._aggregates(lambda: display.popular_products(2)), ([self.b.pk, self.a.pk], 1))


class PopularRankingTests(TestCase):
    """Ruling: take the top 12 by recent sales, photographed products (own image) first, then the
    rest; show `limit`. Never lead with a sold-out product when an in-stock one is in the 12."""
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.addCleanup(cache.clear)
        self.cat = Category.objects.create(name='Regulators')
        from orders.tests.test_models import make_order
        from orders.tests.test_views import confirm
        self.order = confirm(make_order())

    def product(self, sku, units, image='', stock=5):
        from orders.models import OrderItem
        p = Product.objects.create(sku=sku, name=sku, category=self.cat, unit_price='10.00',
                                   stock_quantity=stock, image=image)
        OrderItem.objects.create(order=self.order, product=p, quantity=units, unit_price='10.00',
                                 line_total='10.00')
        return p

    def ranked(self, limit=4):
        from products.display import popular_products
        return [p.sku for p in popular_products(limit)]

    def test_photographed_best_sellers_come_first_within_the_top_12(self):
        for i in range(10):
            self.product(f'HOSE-{i}', units=100 - i)        # best sellers, no photo
        self.product('MASK-A', units=50, image='img/photos/mask-snorkel.png')
        self.product('MASK-B', units=40, image='img/photos/mask-snorkel.png')
        self.product('LIGHT-13', units=1, image='img/photos/dive-light.jpg')  # 13th: outside the 12
        self.assertEqual(self.ranked(), ['MASK-A', 'MASK-B', 'HOSE-0', 'HOSE-1'])

    def test_a_sold_out_product_never_leads_when_an_in_stock_one_is_available(self):
        self.product('MASK-A', units=50, image='img/photos/mask-snorkel.png', stock=0)
        self.product('HOSE-0', units=90)
        self.product('MASK-B', units=40, image='img/photos/mask-snorkel.png')
        self.assertEqual(self.ranked(), ['MASK-B', 'MASK-A', 'HOSE-0'])
        Product.objects.filter(sku='MASK-B').update(stock_quantity=0)
        self.assertEqual(self.ranked(), ['HOSE-0', 'MASK-A', 'MASK-B'])
        Product.objects.filter(sku='HOSE-0').update(stock_quantity=0)
        self.assertEqual(self.ranked(), ['MASK-A', 'MASK-B', 'HOSE-0'])  # all sold out: plain order


class ConsoleProductListTests(TestCase):
    """Console Products (Task 4): staff read-only (no edit, no cost), admin gets Edit."""

    def setUp(self):
        self.product = Product.objects.create(sku='FIN-1', name='Reef fins', unit_price=Decimal('99.00'),
                                              cost=Decimal('41.37'), stock_quantity=0)

    def login_as(self, role):
        account = Account.objects.create(username=f'u-{role}', password_hash='x', account_type=role)
        session = self.client.session
        session['account_id'] = account.account_id
        session.save()

    def test_staff_sees_products_read_only_without_cost(self):
        self.login_as('staff')
        r = self.client.get(reverse('products:staff_list'))
        self.assertContains(r, 'Reef fins')
        self.assertContains(r, 'Out of stock')
        self.assertNotContains(r, '41.37')
        self.assertNotContains(r, reverse('products:product_edit', args=[self.product.pk]))

    def test_admin_gets_edit_links_and_filters_work(self):
        self.login_as('admin')
        r = self.client.get(reverse('products:staff_list'), {'stock': 'out'})
        self.assertContains(r, reverse('products:product_edit', args=[self.product.pk]))
        r = self.client.get(reverse('products:staff_list'), {'q': 'nothing-like-this'})
        self.assertContains(r, 'No products match')

    def test_admin_edits_cost_image_attributes_and_size_chart(self):
        self.login_as('admin')
        url = reverse('products:product_edit', args=[self.product.pk])
        data = {'sku': 'FIN-1', 'name': 'Reef fins', 'unit_price': '99.00', 'cost': '45.00', 'currency': 'CAD',
                'stock_quantity': '0', 'original_stock': '0', 'original_price': '99.00', 'reorder_level': '10',
                'is_active': 'on',
                'image': 'img/photos/fins.png', 'attributes': '{"fitting": "open heel"}',
                'size_chart': '[{"size": "M", "eu": "40-41"}]'}
        r = self.client.post(url, data)
        self.assertRedirects(r, reverse('products:staff_list'))
        self.product.refresh_from_db()
        self.assertEqual(self.product.cost, Decimal('45.00'))
        self.assertEqual(self.product.image, 'img/photos/fins.png')
        self.assertEqual(self.product.attributes, {'fitting': 'open heel'})
        self.assertEqual(self.product.size_chart, [{'size': 'M', 'eu': '40-41'}])
        for field, bad in (('image', 'https://evil.example/x.png'), ('image', 'img/../secret.png'),
                           ('image', 'img/photos/fins-typo.png'),  # well-formed, but no such static file
                           ('attributes', '[1, 2]'), ('size_chart', '[{"a": 1}, {"b": 2}]')):
            with self.subTest(field=field, bad=bad):
                r = self.client.post(url, {**data, field: bad})
                self.assertEqual(r.status_code, 200)
                self.assertTrue(r.context['form'].errors.get(field))


class CategoryPhotoTests(TestCase):
    def test_every_category_gets_its_own_photo_however_big_the_first_one_is(self):
        # A seam: the query was capped at 500 rows ordered by category, so a category after a big
        # photographed one silently fell back to the default photo
        from products.display import DEFAULT_CATEGORY_PHOTO, category_photos
        big, small, bare = (Category.objects.create(name=n) for n in ('Big', 'Small', 'Bare'))
        Product.objects.bulk_create(
            Product(sku=f'BIG-{i}', name=f'Big {i}', category=big, unit_price=Decimal('1.00'),
                    stock_quantity=1, image='img/products/big.jpg') for i in range(501))
        Product.objects.create(sku='SMALL-1', name='Small', category=small, unit_price=Decimal('1.00'),
                               stock_quantity=1, image='img/products/small.jpg')
        with self.assertNumQueries(1):
            photos = category_photos([big, small, bare])
        self.assertEqual(photos, {big.pk: 'img/products/big.jpg', small.pk: 'img/products/small.jpg',
                                  bare.pk: DEFAULT_CATEGORY_PHOTO})


class CardSubtitleTests(TestCase):
    """Landing "Popular this week" subtitle: two attributes, e.g. "Low-volume lens · Navy"."""
    def subtitle(self, attributes, category=None):
        from products.display import card_subtitle
        return card_subtitle(Product(name='x', attributes=attributes, category=category))

    def test_formats_known_attributes_and_skips_internal_keys(self):
        self.assertEqual(self.subtitle({'family': 'reef-3mm', 'thickness_mm': 3, 'style': 'shorty'}),
                         '3 mm · Shorty')
        self.assertEqual(self.subtitle({'lumens': 2000}), '2000 lumens')
        self.assertEqual(self.subtitle({'modes': 'air and nitrox', 'depth_rating': '100 m', 'lens': 'x'}),
                         'Air and nitrox · Rated to 100 m')
        self.assertEqual(self.subtitle({'blade': 'split', 'size': 'M', 'family': 'glide'}), 'Split blade · Size M')

    def test_falls_back_to_the_category_label_then_nothing(self):
        cat = Category(name='Accessories & Safety', nav_label='Accessories')
        self.assertEqual(self.subtitle({}, cat), 'Accessories')
        self.assertEqual(self.subtitle({}), '')
        self.assertEqual(self.subtitle({'thickness_mm': ['odd']}), '')


class CategoryStorefrontFieldsTests(TestCase):
    """Admin sets a short menu label and display order; seeded names get them automatically."""
    def setUp(self):
        from accounts.models import ROLE_ADMIN
        admin = Account.objects.create(username='ada', password_hash='x', account_type=ROLE_ADMIN)
        session = self.client.session
        session['account_id'] = admin.account_id
        session.save()

    def test_admin_sets_label_and_order_on_the_category_form(self):
        category = Category.objects.create(name='Dive Computers & Instruments')
        self.client.post(reverse('products:category_edit', args=[category.pk]),
                         {'name': category.name, 'nav_label': 'Computers', 'position': 4, 'description': ''})
        category.refresh_from_db()
        self.assertEqual((category.nav_label, category.position, category.short_name), ('Computers', 4, 'Computers'))

    def test_seeded_categories_get_short_labels(self):
        call_command('create_sample_data', verbosity=0, **SAMPLE_PASSWORDS)
        masks = Category.objects.get(name='Masks & Snorkels')
        self.assertEqual((masks.nav_label, masks.position), ('Masks & snorkels', 1))
