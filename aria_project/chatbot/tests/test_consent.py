import json
from unittest import mock

from django.test import override_settings
from django.urls import reverse

from chatbot import consent, retrieval, views
from chatbot.tests.test_stream import FakeChatProvider, IndexedTestCase, chunk, events, login, make_account, post

CONSENT = reverse('chatbot:consent')


def set_consent(client, value):
    return client.post(CONSENT, data=json.dumps({'consent': value}), content_type='application/json')


@mock.patch.object(retrieval, '_embed_question', return_value=[0.0] * 384)
@override_settings(ARIA_LLM_PROVIDER='ollama')
class ConsentGateTests(IndexedTestCase):
    """AI-09: nothing is sent to the chat model before the visitor agrees (per session, revocable)."""

    def setUp(self):
        super().setUp()
        login(self.client, make_account('cust-consent'), ai_consent=False)

    def test_answer_without_consent_is_409_and_the_model_is_not_called(self, _embed):
        with mock.patch.object(retrieval, '_search_chunks', return_value=[chunk(similarity=0.7)]), \
                mock.patch.object(views, 'get_chat_provider') as get_provider:
            response = post(self.client)
        self.assertEqual(response.status_code, 409)
        body = response.json()
        self.assertTrue(body['consent_required'])
        self.assertEqual(body['provider']['name'], 'ollama')
        self.assertFalse(body['provider']['external'])
        get_provider.assert_not_called()

    def test_refusal_needs_no_consent(self, _embed):
        with mock.patch.object(retrieval, '_search_chunks', return_value=[]), \
                mock.patch.object(views, 'get_chat_provider') as get_provider:
            parsed = events(post(self.client, 'What is the capital of France?'))
        self.assertEqual(parsed[-1], ('done', {'refused': True}))
        get_provider.assert_not_called()

    def test_consent_then_answer_then_withdraw(self, _embed):
        self.assertEqual(set_consent(self.client, True).json()['consent'], True)
        provider = FakeChatProvider(['Within 30 days.'])
        with mock.patch.object(retrieval, '_search_chunks', return_value=[chunk(similarity=0.7)]), \
                mock.patch.object(views, 'get_chat_provider', return_value=provider):
            self.assertEqual(events(post(self.client))[-1], ('done', {}))
            self.assertEqual(set_consent(self.client, False).json()['consent'], False)
            self.assertEqual(post(self.client).status_code, 409)
        self.assertEqual(len(provider.calls), 1)

    def test_consent_for_another_provider_does_not_count(self, _embed):
        set_consent(self.client, True)
        with override_settings(ARIA_LLM_PROVIDER='claude'), \
                mock.patch.object(retrieval, '_search_chunks', return_value=[chunk(similarity=0.7)]), \
                mock.patch.object(views, 'get_chat_provider') as get_provider:
            self.assertEqual(post(self.client).status_code, 409)
        get_provider.assert_not_called()


class ConsentEndpointTests(IndexedTestCase):
    def test_guest_can_give_and_withdraw_consent(self):
        response = set_consent(self.client, True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session[consent.SESSION_KEY]['provider'], 'ollama')
        set_consent(self.client, False)
        self.assertNotIn(consent.SESSION_KEY, self.client.session)

    @override_settings(ARIA_LLM_PROVIDER='claude')
    def test_external_provider_is_labelled(self):
        provider = set_consent(self.client, True).json()['provider']
        self.assertTrue(provider['external'])
        self.assertIn('Anthropic', provider['label'])

    @override_settings(ARIA_RATE_LIMITS={'chat_consent': (2, 600)})
    def test_rate_limited_per_session_and_ip(self):
        self.assertEqual(set_consent(self.client, True).status_code, 200)
        self.assertEqual(set_consent(self.client, False).status_code, 200)
        response = set_consent(self.client, True)
        self.assertEqual(response.status_code, 429)
        self.assertIn('error', response.json())
        self.assertNotIn(consent.SESSION_KEY, self.client.session)  # the refused POST changed nothing

    def test_bad_bodies(self):
        for body in ('nope', '{"consent": "yes"}', '[]', '{}'):
            with self.subTest(body=body):
                response = self.client.post(CONSENT, data=body, content_type='application/json')
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.get(CONSENT).status_code, 405)
