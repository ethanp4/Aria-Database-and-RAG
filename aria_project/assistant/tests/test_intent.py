from django.test import SimpleTestCase

from assistant.intent import parse


class MeasurementTests(SimpleTestCase):
    def test_metric_height_and_weight(self):
        q = parse('Which wetsuit fits 178 cm, 75 kg?')
        self.assertEqual(q.measurements, {'height_cm': 178.0, 'weight_kg': 75.0})
        self.assertEqual(q.types, ['wetsuit'])
        self.assertIn('size', q.wants)

    def test_imperial_height_and_weight_are_converted(self):
        q = parse("I'm 5'10\" and 165 lbs, what size BCD?")
        self.assertAlmostEqual(q.measurements['height_cm'], 177.8, places=1)
        self.assertAlmostEqual(q.measurements['weight_kg'], 74.8, places=1)
        self.assertEqual(q.types, ['bcd'])

    def test_height_in_metres(self):
        self.assertEqual(parse('I am 1.78 m tall').measurements, {'height_cm': 178.0})

    def test_labelled_chest_and_waist(self):
        q = parse('chest 99 cm, waist is 84cm, height 178')
        self.assertEqual(q.measurements, {'chest_cm': 99.0, 'waist_cm': 84.0, 'height_cm': 178.0})

    def test_label_after_the_number(self):
        q = parse('178 cm tall with a 99 cm chest')
        self.assertEqual(q.measurements, {'height_cm': 178.0, 'chest_cm': 99.0})

    def test_chest_in_inches(self):
        self.assertAlmostEqual(parse('chest 39 in').measurements['chest_cm'], 99.1, places=1)

    def test_shoe_sizes(self):
        self.assertEqual(parse('fins for EU 42').measurements, {'eu': 42.0})
        self.assertEqual(parse('my boot size is 9').measurements, {'us': 9.0})
        self.assertEqual(parse('shoe size 43').measurements, {'eu': 43.0})

    def test_unrelated_numbers_are_not_measurements(self):
        self.assertEqual(parse('What is the status of AR-000123?').measurements, {})
        self.assertEqual(parse('Is the 7 mm wetsuit in stock?').measurements, {})


class WaterAndThicknessTests(SimpleTestCase):
    def test_celsius(self):
        q = parse('What wetsuit for 14°C water?')
        self.assertEqual(q.water_temp_c, 14.0)
        self.assertIn('thickness', q.wants)

    def test_fahrenheit_is_converted(self):
        self.assertAlmostEqual(parse('the water is 60 F').water_temp_c, 15.6, places=1)
        self.assertAlmostEqual(parse('water around 72 degrees').water_temp_c, 22.2, places=1)

    def test_thickness(self):
        self.assertEqual(parse('Is the 7mm wetsuit warm enough?').thickness_mm, 7.0)
        self.assertEqual(parse('a 5/4 mm suit').thickness_mm, 5.0)


class WantsTests(SimpleTestCase):
    def test_stock(self):
        q = parse('Which BCDs are in stock?')
        self.assertEqual(q.types, ['bcd'])
        self.assertEqual(q.wants, {'stock'})

    def test_price(self):
        q = parse('How much is the dive torch?')
        self.assertEqual(q.types, ['light'])
        self.assertIn('price', q.wants)

    def test_compatibility(self):
        q = parse('Will the first stage fit a yoke valve?')
        self.assertEqual(q.types, ['regulator'])
        self.assertEqual(q.valve, 'yoke')
        self.assertIn('compat', q.wants)
        self.assertEqual(parse('DIN regulator for my tank').valve, 'din')
        self.assertTrue(parse('Can this BCD take twin tanks?').twin)

    def test_plain_product_mention_is_a_search(self):
        self.assertEqual(parse('show me fins').wants, {'search'})

    def test_slang(self):
        self.assertEqual(parse('need a wetty for 178 cm').types, ['wetsuit'])
        self.assertEqual(parse('which regs do you sell').types, ['regulator'])

    def test_bc_is_not_a_bcd(self):
        # British Columbia, not a buoyancy compensator
        self.assertEqual(parse('Do you ship to BC?').types, [])


class PolicyTopicTests(SimpleTestCase):
    """Store-policy words win over a gear noun; only fit/size/stock/price/compat stay catalogue."""

    def test_policy_words_with_gear_are_policy_not_search(self):
        for text in ('how long do I have to return a wetsuit?', 'can I return a wetsuit',
                     'does shipping cost extra for fins', 'Is there a warranty on this regulator?',
                     'can I exchange my BCD', 'cancel my fins order', 'do you charge tax on masks',
                     'I want a refund for my dive computer', 'how long does delivery of a BCD take'):
            with self.subTest(text=text):
                q = parse(text)
                self.assertTrue(q.policy)
                self.assertNotIn('search', q.wants)

    def test_catalogue_questions_are_not_policy(self):
        for text in ('which wetsuit size for 178 cm 75 kg', 'Which BCDs are in stock?',
                     'How much is the dive torch?', 'Will the first stage fit a yoke valve?', 'show me fins'):
            with self.subTest(text=text):
                self.assertFalse(parse(text).policy)


class LimitTests(SimpleTestCase):
    """Feature card 2104:26 "Aria can't check, so it won't guess"."""

    def test_cant_check_topics(self):
        cases = {
            'Do I need my PADI certification to buy a regulator?': 'certification',
            'Am I fit to dive with asthma?': 'medical',
            'Is this computer safe for a 40 m dive?': 'dive_plan',
            'How deep can I go with this BCD?': 'dive_plan',
            'When was my regulator last serviced?': 'service_history',
            'Is it cheaper on Amazon?': 'other_sites',
            'What do reviews say about these fins?': 'other_sites',
        }
        for text, limit in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse(text).limit, limit)

    def test_fit_question_is_not_medical(self):
        self.assertIsNone(parse('Which wetsuit fits 178 cm, 75 kg?').limit)
        self.assertIsNone(parse('What fits a yoke valve?').limit)

    def test_ordinary_shopping_words_are_not_refused(self):
        for text in ('Does this qualify for the sale?', 'Do these fins qualify for free shipping?',
                     'Do you sell a heart-rate computer?', 'Can you review my order?',
                     'I want to review my cart before checkout'):
            with self.subTest(text=text):
                self.assertIsNone(parse(text).limit)

    def test_narrowed_topics_are_still_refused(self):
        cases = {
            'Am I qualified to dive at night?': 'certification',
            'Which dive qualifications do I need?': 'certification',
            'I have a heart condition, can I use this regulator?': 'medical',
            'Is the reef BCD good? Any reviews?': 'other_sites',
            'What do customer reviews say?': 'other_sites',
        }
        for text, limit in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse(text).limit, limit)


class BrowseIntentTests(SimpleTestCase):
    """Task 13: catalogue-browse phrasings name a gear type and a want, so they stay off the policy bot."""

    def test_oxygen_tank_is_a_tank_question(self):
        q = parse('what type of oxygen tanks do you sell here')
        self.assertEqual(q.types, ['tank'])
        self.assertTrue(q.oxygen)
        self.assertIn('stock', q.wants)
        self.assertFalse(q.policy)

    def test_cylinder_and_show_me(self):
        self.assertEqual(parse('do you have aluminium cylinders?').types, ['tank'])
        q = parse('show me fins')
        self.assertEqual(q.types, ['fins'])
        self.assertEqual(q.wants, {'search'})
        self.assertFalse(parse('show me fins').oxygen)

    def test_tank_followed_by_a_noun_is_an_accessory_candidate(self):
        # only a candidate: answers.compose uses it when a product name matches, else it is a tank
        q = parse('do you sell tank pressure transmitters')
        self.assertEqual(q.accessory, 'tank pressure transmitters')
        self.assertIn('tank', q.types)
        self.assertEqual(parse('do you sell tank straps?').accessory, 'tank straps')
        for text in ('what type of oxygen tanks do you sell here', 'any tanks for sale', 'Which BCD works with twin tanks?'):
            with self.subTest(text=text):
                self.assertIsNone(parse(text).accessory)
