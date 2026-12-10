from django.test import SimpleTestCase

from chatbot.query import Vocabulary, distance, normalise

DOC_TEXT = """
Returns and refunds. How long do you have? You can return an item within 30 days after delivery. Request a refund online.
Wetsuit size and thickness guide. Shipping is free on orders over 150. Cancel an order: contact us.
Payment declined: your card was not charged. Reset your password with support. Parcel arrived late.
Sales tax in Quebec and Ontario. Warranty on a regulator. Capture the payment. Something else.
"""


def vocab():
    return Vocabulary.from_texts([DOC_TEXT])


class DistanceTests(SimpleTestCase):
    def test_counts_a_transposition_as_one_edit(self):
        self.assertEqual(distance('retrun', 'return'), 1)
        self.assertEqual(distance('paymnet', 'payment'), 1)
        self.assertEqual(distance('ordr', 'order'), 1)
        self.assertEqual(distance('warrenty', 'warranty'), 1)
        self.assertEqual(distance('abc', 'xyz'), 3)

    def test_gives_up_past_the_limit(self):
        self.assertGreater(distance('france', 'refund', limit=2), 2)


class NormaliseTests(SimpleTestCase):
    def test_lowercases_and_keeps_known_words(self):
        self.assertEqual(normalise('How long do I have to RETURN an item?', vocab()),
                         'how long do i have to return an item')

    def test_corrects_misspellings_against_the_document_vocabulary(self):
        cases = {
            'how lnog do i have to retrun somthing': 'how long do i have to return something',
            'can i cancle my ordr': 'can i cancel my order',
            'my paymnet was declinde': 'my payment was declined',
            'how do i reset my pasword': 'how do i reset my password',
            'whats the tax in quebek': 'whats the tax in quebec',
            'warrenty on a regulater': 'warranty on a regulator',
            'my parcle never arived': 'my parcel never arrived',
        }
        for typed, expected in cases.items():
            with self.subTest(typed=typed):
                self.assertEqual(normalise(typed, vocab()), expected)

    def test_expands_synonyms_and_slang(self):
        self.assertEqual(normalise('how do I send back my wetty', vocab()), 'how do i return my wetsuit')
        self.assertEqual(normalise('I want my money back', vocab()), 'i want my refund')
        self.assertEqual(normalise('my reg free flows', vocab()), 'my regulator free flows')

    def test_corrects_short_words_against_common_english_and_phrases(self):
        # E2E A2: "mony bak" stayed misspelled, so the refund question was refused
        v = Vocabulary.from_texts([DOC_TEXT + ' Many items. Bank card. Money order.'])
        self.assertEqual(normalise('how do i get my mony bak', v), 'how do i get my refund')
        self.assertEqual(normalise('i want my mony bak', vocab()), 'i want my refund')
        self.assertEqual(normalise('can i send it bak', vocab()), 'can i return')

    def test_stop_words_lose_ties(self):
        # "many" (a stop word) must not beat "money" for "mony"
        v = Vocabulary.from_texts(['many many many items', 'money order'])
        self.assertEqual(normalise('mony', v), 'money')

    def test_short_words_are_only_corrected_into_common_words_or_phrases(self):
        self.assertEqual(normalise('my dog ate it', vocab()), 'my dog ate it')

    def test_leaves_unrelated_words_alone(self):
        # off-topic words must not be "corrected" into shop vocabulary (invariant 6)
        self.assertEqual(normalise('What is the capital of France?', vocab()), 'what is the capital of france')
        self.assertEqual(normalise('give me a recipe for lasagna', vocab()), 'give me a recipe for lasagna')

    def test_keeps_real_word_forms_of_document_words(self):
        v = Vocabulary.from_texts(['information collected', 'prescription lenses', 'return items', 'correct'])
        self.assertEqual(normalise('what does aria collect', v), 'what does aria collect')
        self.assertEqual(normalise('crack in the lens', v), 'crack in the lens')
        self.assertEqual(normalise('returned item', v), 'returned item')

    def test_corrects_a_bounded_number_of_words(self):
        question = ' '.join(['ordr'] * 30)
        self.assertEqual(normalise(question, vocab()).split().count('order'), 20)

    def test_keeps_order_references_and_numbers(self):
        self.assertEqual(normalise('Where is AR-000123? 7 mm', vocab()), 'where is ar-000123 7 mm')

    def test_empty_vocabulary_only_lowercases_and_expands(self):
        self.assertEqual(normalise('Send back my WETTY', Vocabulary.from_texts([])), 'return my wetsuit')

    def test_search_terms_skip_stop_words(self):
        self.assertEqual(Vocabulary.search_terms('where is the order ar-000012 7 mm wetsuit'),
                         ['7', 'mm', 'order', 'wetsuit'])


RELATED_TEXT = DOC_TEXT + """
Care for your wetsuit. Contact our staff. A defective or damaged item. Service your regulator once a year.
Payment methods. Neoprene keeps you warm.
"""


def related_vocab():
    return Vocabulary.from_texts([RELATED_TEXT])


class RelatedTermTests(SimpleTestCase):
    """Everyday wording mapped onto the documents' words (rag/eval/related-terms.yaml, 2026-12-08)."""

    def test_related_terms(self):
        for question, expected in (
                ('how do I get my cash back', 'how do i get my refund'),
                ('can I pay with paypal', 'can i pay with payment methods'),
                ('the box showed up all smashed', 'the box showed up all damaged'),
                ('my regulator stopped working', 'my regulator defective warranty'),
                ('can I speak to a real person', 'can i speak to a contact staff'),
                ('when does my reg need a tune up', 'when does my regulator need a service')):
            with self.subTest(question=question):
                self.assertEqual(normalise(question, related_vocab()), expected)

    def test_bc_is_a_province_after_a_place_word_and_a_bcd_otherwise(self):
        self.assertEqual(normalise('is there sales tax in BC', related_vocab()), 'is there sales tax in bc')
        self.assertEqual(normalise('my BC leaks', related_vocab()), 'my bcd leaks')

    def test_an_expansion_is_not_repeated_on_the_second_pass(self):
        self.assertEqual(normalise('how do I look after my neoprene', related_vocab()),
                         'how do i care for my neoprene wetsuit')

    def test_common_words_are_not_corrected_into_document_words(self):
        for word in ('stuck', 'stuff', 'cash', 'till', 'worth', 'spot', 'apple'):
            with self.subTest(word=word):
                self.assertFalse(related_vocab().correctable(word))
