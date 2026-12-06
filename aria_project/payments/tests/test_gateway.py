import re
import uuid
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings

from payments.gateway import FakeGateway, GatewayTimeout, get_gateway
from payments.test_cards import TEST_CARDS


class FakeGatewayTests(SimpleTestCase):
    def test_fake_gateway_outcomes_by_token(self):
        gw = FakeGateway()

        r = gw.authorize('tok_ok', 10)
        self.assertTrue(r.ok)
        self.assertIsNone(r.error)
        self.assertTrue(r.ref.startswith('fake_tok_ok_'))
        self.assertTrue(gw.capture(r.ref).ok)
        self.assertTrue(gw.void(r.ref).ok)

        r = gw.authorize('tok_decline', 10)
        self.assertFalse(r.ok)
        self.assertEqual(r.error, 'card_declined')

        with self.assertRaises(GatewayTimeout):
            gw.authorize('tok_timeout_authorize', 10)

        r = gw.authorize('tok_timeout_capture', 10)
        self.assertTrue(r.ok)
        with self.assertRaises(GatewayTimeout):
            gw.capture(r.ref)
        self.assertTrue(gw.void(r.ref).ok)

        r = gw.authorize('tok_nonsense', 10)
        self.assertFalse(r.ok)
        self.assertEqual(r.error, 'invalid_token')

    def test_fake_gateway_records_calls(self):
        gw = FakeGateway()
        ref = gw.authorize('tok_ok', 5).ref
        gw.capture(ref)
        gw.void(ref)
        self.assertEqual(gw.calls, [('authorize', 'tok_ok'), ('capture', ref), ('void', ref)])

    @override_settings(ARIA_PAYMENT_GATEWAY='payments.gateway.FakeGateway')
    def test_get_gateway_uses_setting(self):
        self.assertIsInstance(get_gateway(), FakeGateway)


class TestCardsTests(SimpleTestCase):
    def test_test_cards_never_hold_more_than_four_digits(self):
        self.assertTrue(TEST_CARDS)
        for card in TEST_CARDS.values():
            self.assertRegex(card.last4, r'^\d{4}$')
            for value in vars(card).values():
                self.assertFalse(re.fullmatch(r'\d{5,}', str(value)))


class FakeGatewayRefundTests(SimpleTestCase):
    # the fake remembers keys across instances, so keys are unique per test
    def setUp(self):
        self.prefix = uuid.uuid4().hex

    def key(self, name):
        return f'{self.prefix}-{name}'

    def payment(self, amount='50.00'):
        gw = FakeGateway()
        ref = gw.authorize('tok_ok', amount).ref
        return SimpleNamespace(gateway_ref=ref, amount=Decimal(amount))

    def test_same_key_returns_same_result_and_refunds_once(self):
        p = self.payment()
        gw = FakeGateway()
        first = gw.refund(p, '20.00', self.key('a'))
        again = FakeGateway().refund(p, '20.00', self.key('a'))  # a new instance, like get_gateway()
        self.assertTrue(first.ok)
        self.assertEqual(first, again)
        # only 20 of 50 is used, so 30 more is still allowed
        self.assertTrue(gw.refund(p, '30.00', self.key('b')).ok)
        self.assertEqual(gw.refund(p, '0.01', self.key('c')).error, 'invalid_refund_amount')

    def test_refunds_never_exceed_captured_amount(self):
        p = self.payment('10.00')
        r = FakeGateway().refund(p, '10.01', self.key('over'))
        self.assertFalse(r.ok)
        self.assertEqual(r.error, 'invalid_refund_amount')

    def test_key_reused_for_another_amount_is_rejected(self):
        p = self.payment()
        gw = FakeGateway()
        self.assertTrue(gw.refund(p, '5.00', self.key('x')).ok)
        self.assertEqual(gw.refund(p, '6.00', self.key('x')).error, 'idempotency_key_reused')
        self.assertEqual([c for c in gw.calls if c[0] == 'refund'],
                         [('refund', self.key('x')), ('refund', self.key('x'))])
