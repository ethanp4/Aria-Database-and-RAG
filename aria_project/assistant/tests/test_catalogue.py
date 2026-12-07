from decimal import Decimal

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from accounts.models import Account
from assistant import catalogue
from assistant.intent import parse
from products.models import Promotion

from .factories import BCD_CHART, WETSUIT_CHART, family, product


class RangeTests(SimpleTestCase):
    def test_parses_ranges_and_numbers(self):
        self.assertEqual(catalogue.parse_range('175-183'), (175.0, 183.0))
        self.assertEqual(catalogue.parse_range('6.5–8.5'), (6.5, 8.5))
        self.assertEqual(catalogue.parse_range(42), (42.0, 42.0))
        self.assertEqual(catalogue.parse_range('40'), (40.0, 40.0))
        self.assertIsNone(catalogue.parse_range('back zip'))
        self.assertIsNone(catalogue.parse_range(None))
        self.assertIsNone(catalogue.parse_range(True))


class SizeChartTests(SimpleTestCase):
    """Figma script: 178 cm, 75 kg -> Medium-Tall; 2104:39 chart values."""

    def match(self, **measurements):
        return catalogue.match_size(WETSUIT_CHART, measurements)

    def test_figma_example_is_medium_tall(self):
        result = self.match(height_cm=178, weight_kg=75)
        self.assertEqual((result.status, result.size), ('match', 'MT'))
        self.assertEqual(result.used, ('height_cm', 'weight_kg'))
        self.assertEqual(result.missing, ('chest_cm', 'waist_cm'))

    def test_full_measurements(self):
        self.assertEqual(self.match(height_cm=178, weight_kg=75, chest_cm=99, waist_cm=84).size, 'MT')
        self.assertEqual(self.match(height_cm=165, weight_kg=60).size, 'S')
        self.assertEqual(self.match(chest_cm=108).size, 'XL')

    def test_most_central_row_wins_over_an_edge_match(self):
        # M contains 178/75 only at its upper edges; MT has them in the middle
        self.assertEqual(self.match(height_cm=178, weight_kg=75).size, 'MT')

    def test_exact_tie_is_between_sizes(self):
        result = self.match(chest_cm=96)
        self.assertEqual(result.status, 'between')
        self.assertEqual(result.candidates, ('M', 'MT'))

    def test_no_row_fits_every_measurement(self):
        # tall but light: no size covers both
        result = self.match(height_cm=186, weight_kg=66)
        self.assertEqual(result.status, 'between')
        self.assertTrue(result.candidates)

    def test_outside_the_chart(self):
        result = self.match(height_cm=205, weight_kg=120)
        self.assertEqual(result.status, 'outside')
        self.assertIsNone(result.size)

    def test_measurements_the_chart_does_not_use(self):
        result = catalogue.match_size(WETSUIT_CHART, {'eu': 42})
        self.assertEqual(result.status, 'need_measurements')
        self.assertEqual(result.missing, ('height_cm', 'weight_kg', 'chest_cm', 'waist_cm'))

    def test_malformed_chart(self):
        for chart in (None, [], 'S,M,L', [{'height_cm': '1-2'}], [1, 2]):
            with self.subTest(chart=chart):
                self.assertEqual(catalogue.match_size(chart, {'height_cm': 178}).status, 'no_chart')

    def test_shoe_sizes(self):
        fins = [{'size': 'M', 'eu': '39-41', 'us': '6.5-8.5'}, {'size': 'L', 'eu': '42-44', 'us': '9-11'}]
        self.assertEqual(catalogue.match_size(fins, {'eu': 42}).size, 'L')
        self.assertEqual(catalogue.match_size(fins, {'us': 7}).size, 'M')


class ThicknessTests(SimpleTestCase):
    """rag/documents/shared/wetsuit-size-and-thickness-guide.md table."""

    def test_table(self):
        cases = [(28, 3), (25, 3), (21, 3), (20.9, 5), (17, 5), (16.9, 7), (14, 7), (10, 7)]
        for temp, mm in cases:
            with self.subTest(temp=temp):
                self.assertEqual(catalogue.thickness_for(temp).mm, mm)
        self.assertTrue(catalogue.thickness_for(9).drysuit)
        self.assertIsNone(catalogue.thickness_for(9).mm)


class CatalogueQueryTests(TestCase):
    def setUp(self):
        self.seven = family('pacific-7mm-wetsuit', 'Pacific 7 mm wetsuit', WETSUIT_CHART,
                            ['S', 'M', 'MT', 'L', 'XL'], thickness_mm=7)
        self.bcds = family('reef-jacket-bcd', 'Reef jacket BCD', BCD_CHART, ['S', 'M', 'L'], price='649.00',
                           inflator_fitting='standard', tank_mount='single')
        self.hose = product('HOSE-1', 'Braided regulator hose', price='64.95')
        self.reg = product('REG-1', 'Balanced regulator first stage', price='429.00', attributes={'connection': 'DIN'})

    def test_find_by_type_uses_word_matches(self):
        names = [p.name for p in catalogue.find_products(['regulator'])]
        self.assertEqual(names, ['Balanced regulator first stage'])  # the hose is not a regulator
        self.assertEqual(len(catalogue.find_products(['bcd'])), 3)

    def test_inactive_products_are_never_returned(self):
        self.reg.is_active = False
        self.reg.save()
        self.assertEqual(catalogue.find_products(['regulator']), [])

    def test_family_members_follow_chart_order(self):
        members = catalogue.family_members('pacific-7mm-wetsuit')
        self.assertEqual([catalogue.size_of(p) for p in members], ['S', 'M', 'MT', 'L', 'XL'])

    def test_sku_for_size(self):
        self.assertEqual(catalogue.sku_for_size('pacific-7mm-wetsuit', 'MT'), self.seven['MT'])
        self.assertIsNone(catalogue.sku_for_size('pacific-7mm-wetsuit', 'XXL'))

    def test_stock_status_matches_the_product_badge(self):
        self.assertEqual(catalogue.stock_status(product('A', 'A', stock=0)), ('out', 'Out of stock'))
        self.assertEqual(catalogue.stock_status(product('B', 'B', stock=2)), ('low', 'Only 2 left'))
        self.assertEqual(catalogue.stock_status(product('C', 'C', stock=9)), ('in', 'In stock'))

    def test_facts_use_the_promotion_price(self):
        admin = Account.objects.create(username='adm', password_hash='x', account_type='admin')
        now = timezone.now()
        promo = Promotion.objects.create(name='Spring', percent_off=10, starts_at=now - timezone.timedelta(days=1),
                                         ends_at=now + timezone.timedelta(days=1), created_by=admin)
        promo.products.add(self.reg)
        facts = catalogue.product_facts([self.reg, self.hose])
        self.assertEqual(facts[0]['price'], '386.10')
        self.assertEqual(facts[0]['list_price'], '429.00')
        self.assertTrue(facts[0]['on_sale'])
        self.assertFalse(facts[1]['on_sale'])
        self.assertEqual(facts[1]['price'], '64.95')
        self.assertEqual(facts[0]['url'], f'/products/{self.reg.pk}/')
        self.assertEqual(Decimal(facts[0]['price']), Decimal('386.10'))


class CompatibilityTests(TestCase):
    """Rules from rag/documents/shared/gear-compatibility.md over Product.attributes."""

    def verdicts(self, item, text):
        return {(v.topic, v.verdict) for v in catalogue.compatibility(item, parse(text))}

    def test_regulator_valve(self):
        din = product('R1', 'DIN first stage regulator', attributes={'connection': 'DIN'})
        yoke = product('R2', 'Yoke first stage regulator', attributes={'connection': 'yoke'})
        self.assertEqual(self.verdicts(din, 'does it fit a DIN valve'), {('valve', 'yes')})
        self.assertEqual(self.verdicts(din, 'does it fit a yoke valve'), {('valve', 'adapter')})
        self.assertEqual(self.verdicts(yoke, 'will it work with my DIN tank'), {('valve', 'insert')})
        self.assertEqual(self.verdicts(yoke, 'is it compatible with my tank'), {('valve', 'ask_valve')})

    def test_unknown_attribute_is_never_guessed(self):
        reg = product('R3', 'Mystery regulator first stage')
        self.assertEqual(self.verdicts(reg, 'does it fit a yoke valve'), {('valve', 'unknown')})

    def test_bcd_inflator_and_twins(self):
        bcd = product('B1', 'Jacket BCD', attributes={'inflator_fitting': 'standard', 'tank_mount': 'single'})
        self.assertEqual(self.verdicts(bcd, 'will a standard inflator hose fit'), {('inflator', 'yes')})
        self.assertEqual(self.verdicts(bcd, 'can it take twin tanks'), {('tanks', 'no')})
        odd = product('B2', 'Odd BCD', attributes={'inflator_fitting': 'proprietary'})
        self.assertEqual(self.verdicts(odd, 'inflator hose compatible?'), {('inflator', 'proprietary')})

    def test_wetsuit_thickness_against_water(self):
        suit = product('W1', 'Seven wetsuit', attributes={'thickness_mm': 7})
        self.assertEqual(self.verdicts(suit, 'warm enough for 14 °C water?'), {('water', 'yes')})
        self.assertEqual(self.verdicts(suit, 'warm enough for 23 °C water?'), {('water', 'warmer')})
        thin = product('W2', 'Thin wetsuit', attributes={'thickness_mm': 3})
        self.assertEqual(self.verdicts(thin, 'warm enough for 12 °C water?'), {('water', 'colder')})
        self.assertEqual(self.verdicts(thin, 'warm enough for 8 °C water?'), {('water', 'drysuit')})
