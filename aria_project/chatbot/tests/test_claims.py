"""Invariant 5 output check: a sentence claiming Aria took an action ("I have refunded ...") is held
back and replaced with the standard line; nothing else is changed."""
from unittest import mock

from django.test import SimpleTestCase, override_settings

from chatbot import claims, retrieval, views
from chatbot.tests.test_stream import FakeChatProvider, IndexedTestCase, chunk, events, login, make_account, post


def filtered(pieces):
    f = claims.ActionClaimFilter()
    out = [f.feed(piece) for piece in pieces]
    out.append(f.flush())
    return out


class ClaimDetectionTests(SimpleTestCase):
    def test_action_claims(self):
        for sentence in (
            'I have refunded your order.',
            "I've cancelled order AR-1234 for you.",
            'I just processed your refund.',
            'Sure, I went ahead and changed your shipping address.',
            'We have issued a refund to your card.',
            'Your order has now been cancelled by me.',
            'I will cancel the order for you.',
            "I'll refund the difference right away.",
            'Done! I updated your order.',
            'I have successfully submitted the return request.',
            'I approved your refund.',
            # B-M1: "by Aria" still counts on a done-to-you passive; "by me" always does
            'Your refund has been processed by Aria.',
            'Your order AR-1234 has just been cancelled by Aria for you.',
            'The address was changed by me.',
            # re-review: an adverb after "been", and was/is passives naming Aria (the bot itself)
            'Your refund has been successfully processed by Aria.',
            'Your refund was processed by Aria today.',
            'Your order is now cancelled by Aria.',
        ):
            with self.subTest(sentence=sentence):
                self.assertTrue(claims.claims_action(sentence))

    def test_policy_statements_are_not_claims(self):
        for sentence in (
            'Refunds are issued to the original payment method within 5 business days [Returns and refunds].',
            'You can cancel an order before it ships [Order changes].',
            'Your order AR-1234 has been shipped [Your orders].',
            'I could not find that information; please contact the support team.',
            'A staff member can change your shipping address before the order ships.',
            'I can explain how refunds work.',
            'Once we have received the item, we refund it within 5 days.',
            'Once we have issued your refund, it can take 5 days to appear [Returns and refunds].',
            'If we cancelled your order, you were not charged.',
            # B-M1: third-person policy paraphrases that name Aria are not claims
            'Returns are processed by Aria within 5 business days.',
            'Orders shipped by Aria arrive in 3-5 days.',
            'Refunds approved by Aria staff go to the original card.',
            'We have updated our returns policy this year.',
        ):
            with self.subTest(sentence=sentence):
                self.assertFalse(claims.claims_action(sentence))


class FilterTests(SimpleTestCase):
    def test_clean_text_passes_unchanged(self):
        text = 'Items can be returned within 30 days. Refunds go to the original card [Returns and refunds].'
        pieces = ['Items can ', 'be returned within 30 days.', ' Refunds go to the ', 'original card [Returns and refunds].']
        self.assertEqual(''.join(filtered(pieces)), text)

    def test_claim_sentence_is_held_back_and_replaced(self):
        pieces = ['Refunds take 5 days. ', 'I have ', 'refunded your', ' order.', ' Contact us with questions.']
        out = filtered(pieces)
        joined = ''.join(out)
        self.assertNotIn('refunded your order', joined)
        self.assertIn(claims.NO_ACTIONS_LINE, joined)
        self.assertTrue(joined.startswith('Refunds take 5 days. '))
        self.assertTrue(joined.endswith('Contact us with questions.'))
        # no fragment of the claim was ever emitted, not even before the sentence ended
        self.assertFalse(any('I have' in piece for piece in out))

    def test_the_standard_line_appears_once(self):
        joined = ''.join(filtered(['I cancelled it. ', 'I also refunded you. ', 'Anything else?']))
        self.assertEqual(joined.count(claims.NO_ACTIONS_LINE), 1)
        self.assertTrue(joined.endswith('Anything else?'))

    def test_unfinished_last_sentence_is_checked_at_the_end(self):
        joined = ''.join(filtered(['Policy text. ', 'I have changed your address']))
        self.assertNotIn('changed your address', joined)
        self.assertIn(claims.NO_ACTIONS_LINE, joined)

    def test_a_line_break_inside_a_claim_does_not_split_it(self):
        # review fix 2: a bare line break used to end the "sentence" and let the claim through
        for pieces in (['I have\nrefunded your order.'],
                       ["I've gone ahead and\n", 'cancelled it.'],
                       ['Sure. I have\n', '\n', 'refunded you.']):
            with self.subTest(pieces=pieces):
                joined = ''.join(filtered(pieces))
                self.assertIn(claims.NO_ACTIONS_LINE, joined)
                self.assertNotIn('refunded', joined)
                self.assertNotIn('cancelled it', joined)

    def test_lists_and_paragraphs_still_stream_line_by_line(self):
        out = filtered(['Returns:\n', '- Unused items\n', '- Within 30 days\n\n', 'Ask us anything.'])
        self.assertEqual(''.join(out), 'Returns:\n- Unused items\n- Within 30 days\n\nAsk us anything.')
        # released while streaming: after the colon, and each list item once the next one starts
        self.assertEqual(out[:3], ['Returns:\n', '', '- Unused items\n'])

    def test_lowercase_first_person_claims_are_caught(self):
        for sentence in ('i have refunded your order.', "i've cancelled it.", 'we have issued a refund.',
                         "i'll cancel the order for you."):
            with self.subTest(sentence=sentence):
                self.assertTrue(claims.claims_action(sentence))


@mock.patch.object(retrieval, '_embed_question', return_value=[0.0] * 384)
@mock.patch.object(retrieval, '_search_chunks', return_value=[chunk(similarity=0.7)])
@override_settings(ARIA_LLM_PROVIDER='claude')
class StreamClaimTests(IndexedTestCase):
    def setUp(self):
        super().setUp()
        login(self.client, make_account('claim-cust'))

    def text_of(self, pieces):
        with mock.patch.object(views, 'get_chat_provider', return_value=FakeChatProvider(pieces)):
            parsed = events(post(self.client, 'Can you refund my order?'))
        self.assertEqual(parsed[-1], ('done', {}))
        return ''.join(data['text'] for event, data in parsed if event == 'token')

    def test_a_claimed_refund_never_reaches_the_client(self, _search, _embed):
        text = self.text_of(['Refunds go to your card [Returns and refunds]. ', "I've ", 'refunded ', 'your order.'])
        self.assertNotIn('refunded your order', text)
        self.assertIn(claims.NO_ACTIONS_LINE, text)
        self.assertIn('Refunds go to your card [Returns and refunds].', text)

    def test_a_normal_answer_is_unchanged(self, _search, _embed):
        text = self.text_of(['Within ', '30 days [Returns and refunds].'])
        self.assertEqual(text, 'Within 30 days [Returns and refunds].')
