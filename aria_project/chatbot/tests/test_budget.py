"""Cost guardrails (task 20): a site-wide daily cap on chat-model calls and ARIA_LLM_PROVIDER=off.

At the cap, or with the provider off, Ask Aria never calls the model and never asks for consent:
policy questions get the cited source excerpts with a note, catalogue answers keep their facts.
Invariant 6 is unchanged: no relevant source is still a refusal.
"""
import datetime
from unittest import mock

from django.test import override_settings

from chatbot import budget, providers, retrieval, views
from chatbot.providers import ProviderUnavailable
from chatbot.tests.test_stream import FakeChatProvider, IndexedTestCase, chunk, events, login, make_account, post
from orders.tests.test_models import make_order


def at(year, month, day, hour=12):
    return datetime.datetime(year, month, day, hour, tzinfo=datetime.timezone.utc)


class BudgetCounterTests(IndexedTestCase):
    @override_settings(ARIA_LLM_DAILY_CALLS=3)
    def test_reserve_allows_exactly_the_cap_per_day(self):
        self.assertEqual(budget.mode(), 'on')
        with self.assertLogs('chatbot.budget', 'WARNING') as logs:
            self.assertEqual([budget.reserve() for _ in range(5)], [True, True, True, False, False])
        self.assertEqual(len(logs.output), 1)  # once, when the last call is taken
        self.assertIn('daily chat-model cap reached', logs.output[0])
        self.assertEqual(budget.calls_today(), 3)
        self.assertTrue(budget.exhausted())
        self.assertEqual(budget.mode(), 'paused')

    @override_settings(ARIA_LLM_DAILY_CALLS=1)
    def test_the_count_starts_again_at_utc_midnight(self):
        with mock.patch.object(budget, '_now', return_value=at(2026, 12, 7, 23)):
            self.assertTrue(budget.reserve())
            self.assertFalse(budget.reserve())
        with mock.patch.object(budget, '_now', return_value=at(2026, 12, 8, 0)):
            self.assertEqual(budget.calls_today(), 0)
            self.assertTrue(budget.reserve())

    @override_settings(ARIA_LLM_DAILY_CALLS=2)
    def test_a_lost_hint_never_lets_more_calls_through(self):
        # the slot keys, not the "next" hint, enforce the cap: losing the hint (cache cull) only
        # makes the next reserve scan the taken slots again
        self.assertTrue(budget.reserve())
        self.assertTrue(budget.reserve())
        budget.cache.delete(budget._next_key(budget._day()))
        self.assertFalse(budget.reserve())

    @override_settings(ARIA_LLM_DAILY_CALLS=5)
    def test_the_hint_only_ever_moves_up(self):
        # a slow process that read an old hint and claimed a low free slot must not pull the hint
        # back below what another process already wrote (T20 minor)
        day = budget._day()
        budget.cache.set(budget._next_key(day), 3, timeout=budget.KEY_TTL)
        real_get = budget.cache.get
        stale_reads = [0]                               # the first hint read is out of date

        def get(key, *args, **kwargs):
            if key == budget._next_key(day) and stale_reads:
                return stale_reads.pop()
            return real_get(key, *args, **kwargs)
        with mock.patch.object(budget.cache, 'get', side_effect=get):
            self.assertTrue(budget.reserve())          # took slot 0 from the stale start
        self.assertEqual(budget.cache.get(budget._next_key(day)), 3)

    @override_settings(ARIA_LLM_DAILY_CALLS=5)
    def test_concurrent_reservations_never_exceed_the_cap(self):
        # many workers racing for the last calls: each slot is claimed by one add() only
        import threading
        results, start = [], threading.Barrier(12)

        def worker():
            start.wait()
            results.append(budget.reserve())

        threads = [threading.Thread(target=worker) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results.count(True), 5)

    @override_settings(ARIA_LLM_DAILY_CALLS=0)
    def test_a_cap_of_zero_allows_no_calls(self):
        self.assertFalse(budget.reserve())
        self.assertEqual(budget.mode(), 'paused')

    @override_settings(ARIA_LLM_PROVIDER='off')
    def test_off_is_a_real_provider_value_that_never_calls_a_model(self):
        self.assertEqual(budget.mode(), 'off')
        with self.assertRaises(ProviderUnavailable):
            providers.get_chat_provider()


@mock.patch.object(retrieval, '_embed_question', return_value=[0.0] * 384)
@override_settings(ARIA_LLM_PROVIDER='ollama', ARIA_LLM_DAILY_CALLS=1)
class PolicyAnswerAtTheCapTests(IndexedTestCase):
    def setUp(self):
        super().setUp()
        self.customer = make_account('cust-budget')

    def ask(self, provider, sources, question='How do I return an item?'):
        """(status, events), read inside the patches: the stream is lazy."""
        with mock.patch.object(retrieval, '_search_chunks', return_value=sources), \
                mock.patch.object(views, 'get_chat_provider', return_value=provider):
            response = post(self.client, question)
            return response.status_code, events(response)

    def test_the_cap_switches_to_cited_excerpts_without_calling_the_model(self, _embed):
        login(self.client, self.customer)
        provider = FakeChatProvider(['Within 30 days [Returns and refunds].'])
        self.assertEqual(self.ask(provider, [chunk(similarity=0.7)])[1][-1], ('done', {}))
        self.assertEqual(len(provider.calls), 1)

        status, parsed = self.ask(provider, [chunk(similarity=0.7)])
        self.assertEqual(status, 200)
        self.assertEqual(len(provider.calls), 1)  # the cap: no second model call
        names = [name for name, _ in parsed]
        self.assertEqual(names, ['sources', 'token', 'excerpts', 'done'])
        self.assertEqual(parsed[0][1]['sources'][0]['title'], 'Returns and refunds')  # still cited
        self.assertEqual(parsed[1][1]['text'], views.NOTE_PAUSED)
        self.assertIn('AI answers are paused for today', views.NOTE_PAUSED)
        self.assertEqual(parsed[2][1]['excerpts'][0]['text'], 'Items can be returned within 30 days.')
        self.assertEqual(parsed[2][1]['excerpts'][0]['title'], 'Returns and refunds')
        self.assertEqual(parsed[-1], ('done', {'paused': True}))

    def test_at_the_cap_consent_is_not_asked(self, _embed):
        login(self.client, self.customer, ai_consent=False)
        budget.reserve()  # the day's one call is used up
        provider = mock.Mock()
        status, parsed = self.ask(provider, [chunk(similarity=0.7)])
        self.assertEqual(status, 200)  # not 409 consent_required
        self.assertEqual(parsed[-1], ('done', {'paused': True}))
        provider.stream.assert_not_called()

    def test_invariant_6_unchanged_at_the_cap(self, _embed):
        login(self.client, self.customer)
        budget.reserve()
        provider = mock.Mock()
        parsed = self.ask(provider, [], 'What is the capital of France?')[1]
        self.assertEqual(parsed[0], ('sources', {'sources': []}))
        self.assertEqual(parsed[1], ('token', {'text': views.REFUSAL}))
        self.assertEqual(parsed[-1], ('done', {'refused': True}))
        provider.stream.assert_not_called()

    def test_a_lost_race_for_the_last_call_also_gets_the_excerpts(self, _embed):
        login(self.client, self.customer)
        provider = mock.Mock()
        with mock.patch.object(budget, 'reserve', return_value=False):
            parsed = self.ask(provider, [chunk(similarity=0.7)])[1]
        self.assertEqual(parsed[-1], ('done', {'paused': True}))
        provider.stream.assert_not_called()

    def test_order_records_are_shown_as_an_excerpt_without_their_prompt_tags(self, _embed):
        login(self.client, self.customer)
        budget.reserve()
        order = make_order(account=self.customer)
        parsed = self.ask(mock.Mock(), [], 'Where is my order?')[1]
        excerpts = dict(parsed)['excerpts']['excerpts']
        self.assertEqual(excerpts[0]['title'], 'Your orders')
        self.assertIn(f'Order {order.reference}', excerpts[0]['text'])
        self.assertIn('- Status:', excerpts[0]['text'])
        self.assertNotIn('order_records', excerpts[0]['text'])
        self.assertEqual(dict(parsed)['sources']['sources'][0]['title'], 'Your orders')


@mock.patch.object(retrieval, '_embed_question', return_value=[0.0] * 384)
@override_settings(ARIA_LLM_PROVIDER='off')
class ProviderOffTests(IndexedTestCase):
    def setUp(self):
        super().setUp()
        login(self.client, make_account('cust-off'), ai_consent=False)

    def test_policy_answer_is_the_cited_excerpts_and_no_consent_is_asked(self, _embed):
        with mock.patch.object(retrieval, '_search_chunks', return_value=[chunk(similarity=0.7)]), \
                mock.patch.object(views, 'get_chat_provider') as get_provider:
            response = post(self.client)
            parsed = events(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(parsed[1], ('token', {'text': views.NOTE_OFF}))
        self.assertEqual(parsed[0][1]['sources'][0]['title'], 'Returns and refunds')
        self.assertEqual(parsed[-1], ('done', {'paused': True}))
        get_provider.assert_not_called()
        self.assertEqual(budget.calls_today(), 0)  # nothing counted against the cap

    def test_refusal_unchanged(self, _embed):
        with mock.patch.object(retrieval, '_search_chunks', return_value=[]), \
                mock.patch.object(views, 'get_chat_provider') as get_provider:
            parsed = events(post(self.client, 'What is the capital of France?'))
        self.assertEqual(parsed[-1], ('done', {'refused': True}))
        get_provider.assert_not_called()
