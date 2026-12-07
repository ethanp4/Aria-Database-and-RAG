"""Unit tests for chatbot/providers.py. No network: every client is mocked."""
import importlib.util
import json
import sys
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.error import URLError

from django.test import SimpleTestCase, override_settings

from chatbot import providers
from chatbot.providers import (
    TRUNCATION_NOTE, ClaudeChatProvider, FastEmbedEmbedder, OllamaChatProvider, OllamaEmbedder, ProviderUnavailable,
    get_chat_provider, get_embedder,
)

KEY = {'ANTHROPIC_API_KEY': 'test-key-not-real'}
# The SDK is in requirements.txt, but keep the suite green on an image built without it.
HAS_ANTHROPIC = importlib.util.find_spec('anthropic') is not None


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self.body).encode('utf-8')

    def __iter__(self):
        return iter([json.dumps(line).encode('utf-8') + b'\n' for line in self.body])


class FakeClaudeStream:
    def __init__(self, pieces, stop_reason='end_turn', error=None):
        self.text_stream = iter(pieces)
        self.stop_reason = stop_reason
        self.error = error

    def __enter__(self):
        if self.error is not None:
            raise self.error
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return SimpleNamespace(stop_reason=self.stop_reason)


def fake_anthropic(stream):
    """Patch anthropic.Anthropic so messages.stream(...) returns `stream`; returns the client mock."""
    import anthropic
    client = mock.Mock()
    client.messages.stream.return_value = stream
    return mock.patch.object(anthropic, 'Anthropic', return_value=client), client


class SelectionTests(SimpleTestCase):
    @override_settings(ARIA_LLM_PROVIDER='ollama', ARIA_EMBED_PROVIDER='ollama')
    def test_local_defaults(self):
        self.assertIsInstance(get_chat_provider(), OllamaChatProvider)
        self.assertIsInstance(get_embedder(), OllamaEmbedder)

    @override_settings(ARIA_LLM_PROVIDER='claude', ARIA_EMBED_PROVIDER='fastembed')
    def test_production_providers(self):
        self.assertIsInstance(get_chat_provider(), ClaudeChatProvider)
        self.assertIsInstance(get_embedder(), FastEmbedEmbedder)

    @override_settings(ARIA_LLM_PROVIDER='gpt', ARIA_EMBED_PROVIDER='openai')
    def test_unknown_names_fail_closed(self):
        with self.assertRaises(ProviderUnavailable):
            get_chat_provider()
        with self.assertRaises(ProviderUnavailable):
            get_embedder()


class EmbeddingSpaceIdTests(SimpleTestCase):
    @override_settings(OLLAMA_EMBED_MODEL='all-minilm:l6-v2',
                       ARIA_FASTEMBED_MODEL='sentence-transformers/all-MiniLM-L6-v2')
    def test_both_providers_share_the_canonical_id(self):
        # parity measured at cosine >= 0.999997 (rag/README.md), so they are one space
        self.assertEqual(OllamaEmbedder().model_id, 'all-MiniLM-L6-v2')
        self.assertEqual(FastEmbedEmbedder().model_id, 'all-MiniLM-L6-v2')

    @override_settings(OLLAMA_EMBED_MODEL='nomic-embed-text')
    def test_unknown_model_keeps_its_own_id(self):
        self.assertEqual(OllamaEmbedder().model_id, 'nomic-embed-text')


class ClaudeWithoutSdkTests(SimpleTestCase):
    """Failures that must happen without the anthropic package being importable."""

    def test_missing_key_fails_before_the_sdk_is_touched(self):
        with mock.patch.dict(sys.modules, {'anthropic': None}),                 mock.patch.dict('os.environ', {'ANTHROPIC_API_KEY': '  '}):
            with self.assertRaisesMessage(ProviderUnavailable, 'ANTHROPIC_API_KEY'):
                list(ClaudeChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 512))

    def test_missing_sdk_fails_closed(self):
        with mock.patch.dict(sys.modules, {'anthropic': None}), mock.patch.dict('os.environ', KEY):
            with self.assertRaisesMessage(ProviderUnavailable, 'not installed'):
                list(ClaudeChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 512))


@unittest.skipUnless(HAS_ANTHROPIC, 'anthropic package not installed')
@override_settings(ARIA_CLAUDE_MODEL='claude-haiku-5-5', ARIA_CLAUDE_TIMEOUT=30.0)
class ClaudeChatProviderTests(SimpleTestCase):
    def run_stream(self, stream, system=('Rules.', 'Excerpts.')):
        patcher, client = fake_anthropic(stream)
        with patcher as anthropic_cls, mock.patch.dict('os.environ', KEY):
            pieces = list(ClaudeChatProvider().stream(
                list(system), [{'role': 'user', 'content': 'Q?'}], 512))
        return pieces, client, anthropic_cls

    def test_streams_text_chunks(self):
        pieces, _, _ = self.run_stream(FakeClaudeStream(['Within ', '30 days.']))
        self.assertEqual(pieces, ['Within ', '30 days.'])

    def test_request_shape(self):
        _, client, anthropic_cls = self.run_stream(FakeClaudeStream(['ok']))
        anthropic_cls.assert_called_once_with(api_key='test-key-not-real', timeout=30.0, max_retries=2)
        kwargs = client.messages.stream.call_args.kwargs
        self.assertEqual(kwargs['model'], 'claude-haiku-5-5')
        self.assertEqual(kwargs['max_tokens'], 512)
        self.assertEqual(kwargs['messages'], [{'role': 'user', 'content': 'Q?'}])
        self.assertEqual(kwargs['output_config'], {'effort': 'low'})
        # prompt caching on the stable leading block only
        self.assertEqual(kwargs['system'], [
            {'type': 'text', 'text': 'Rules.', 'cache_control': {'type': 'ephemeral'}},
            {'type': 'text', 'text': 'Excerpts.'},
        ])
        # invariant 5: no tools, so the model has no way to act; no sampling params (rejected by the API)
        for forbidden in ('tools', 'tool_choice', 'temperature', 'top_p', 'top_k'):
            self.assertNotIn(forbidden, kwargs)

    def test_plain_string_system(self):
        _, client, _ = self.run_stream(FakeClaudeStream(['ok']), system=['Only rules.'])
        self.assertEqual(client.messages.stream.call_args.kwargs['system'],
                         [{'type': 'text', 'text': 'Only rules.', 'cache_control': {'type': 'ephemeral'}}])

    def test_api_error_becomes_provider_unavailable(self):
        import anthropic
        import httpx2
        error = anthropic.APIConnectionError(request=httpx2.Request('POST', 'https://api.anthropic.com/v1/messages'))
        with self.assertRaises(ProviderUnavailable):
            self.run_stream(FakeClaudeStream([], error=error))

    def test_refusal_becomes_provider_unavailable(self):
        with self.assertRaises(ProviderUnavailable):
            self.run_stream(FakeClaudeStream(['partial'], stop_reason='refusal'))

    def test_answer_cut_at_max_tokens_gets_a_note(self):
        # B-I5: a stream that stops at the token cap must not look like a complete answer
        pieces, _, _ = self.run_stream(FakeClaudeStream(['Returns are accepted within'], stop_reason='max_tokens'))
        self.assertEqual(pieces[0], 'Returns are accepted within')
        self.assertEqual(''.join(pieces[1:]), TRUNCATION_NOTE)
        self.assertIn('answer cut short', TRUNCATION_NOTE.lower())
        self.assertIn('contact support', TRUNCATION_NOTE)

    def test_complete_answer_has_no_note(self):
        pieces, _, _ = self.run_stream(FakeClaudeStream(['Within 30 days.'], stop_reason='end_turn'))
        self.assertEqual(pieces, ['Within 30 days.'])

    def test_nothing_is_sent_before_iteration(self):
        patcher, client = fake_anthropic(FakeClaudeStream(['ok']))
        with patcher as anthropic_cls, mock.patch.dict('os.environ', KEY):
            ClaudeChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 512)
        anthropic_cls.assert_not_called()


@override_settings(OLLAMA_BASE_URL='http://ollama:11434', OLLAMA_CHAT_MODEL='qwen3:4b-instruct',
                   OLLAMA_EMBED_MODEL='all-minilm:l6-v2')
class OllamaProviderTests(SimpleTestCase):
    def test_chat_joins_system_blocks_and_caps_tokens(self):
        lines = [{'message': {'content': 'Hi'}, 'done': False}, {'message': {'content': ''}, 'done': True}]
        with mock.patch.object(providers, 'urlopen', return_value=FakeResponse(lines)) as urlopen:
            pieces = list(OllamaChatProvider().stream(['Rules.', 'Excerpts.'], [{'role': 'user', 'content': 'Q?'}], 300))
        self.assertEqual(pieces, ['Hi'])
        sent = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual(sent['messages'][0], {'role': 'system', 'content': 'Rules.\n\nExcerpts.'})
        self.assertEqual(sent['messages'][1], {'role': 'user', 'content': 'Q?'})
        self.assertEqual(sent['options']['num_predict'], 300)
        self.assertNotIn('tools', sent)

    def test_chat_keeps_the_model_warm_with_a_small_context(self):
        # speed on a laptop CPU: no cold reload between questions, and a context sized for the
        # trimmed prompt (3 short excerpts) rather than 4096 tokens
        lines = [{'message': {'content': 'Hi'}, 'done': True}]
        with mock.patch.object(providers, 'urlopen', return_value=FakeResponse(lines)) as urlopen:
            list(OllamaChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 350))
        sent = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual(sent['keep_alive'], '30m')
        self.assertEqual(sent['options']['num_ctx'], 2048)
        self.assertEqual(sent['options']['num_predict'], 350)

    def test_answer_cut_at_num_predict_gets_the_same_note(self):
        lines = [{'message': {'content': 'Within 30'}, 'done': False},
                 {'message': {'content': ''}, 'done': True, 'done_reason': 'length'}]
        with mock.patch.object(providers, 'urlopen', return_value=FakeResponse(lines)):
            pieces = list(OllamaChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 5))
        self.assertEqual(pieces, ['Within 30', TRUNCATION_NOTE])

    def test_complete_ollama_answer_has_no_note(self):
        lines = [{'message': {'content': 'Within 30 days.'}, 'done': True, 'done_reason': 'stop'}]
        with mock.patch.object(providers, 'urlopen', return_value=FakeResponse(lines)):
            pieces = list(OllamaChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 350))
        self.assertEqual(pieces, ['Within 30 days.'])

    def test_chat_error_line_raises(self):
        lines = [{'message': {'content': 'Hi'}, 'done': False}, {'error': 'out of memory'}]
        with mock.patch.object(providers, 'urlopen', return_value=FakeResponse(lines)):
            with self.assertRaises(ProviderUnavailable):
                list(OllamaChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 300))

    def test_chat_connection_error_raises(self):
        with mock.patch.object(providers, 'urlopen', side_effect=URLError('refused')):
            with self.assertRaises(ProviderUnavailable):
                list(OllamaChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 300))

    def test_embed_batches_texts(self):
        body = {'embeddings': [[0.1] * 384, [0.2] * 384]}
        with mock.patch.object(providers, 'urlopen', return_value=FakeResponse(body)) as urlopen:
            vectors = OllamaEmbedder().embed(['a', 'b'])
        self.assertEqual(vectors, body['embeddings'])
        sent = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual(sent, {'model': 'all-minilm:l6-v2', 'input': ['a', 'b'], 'truncate': True})

    def test_embed_wrong_size_or_count_raises(self):
        for body in ({'embeddings': [[0.1] * 768]}, {'embeddings': []}, {'nope': 1}):
            with mock.patch.object(providers, 'urlopen', return_value=FakeResponse(body)):
                with self.assertRaises(ProviderUnavailable):
                    OllamaEmbedder().embed(['a'])

    def test_embed_connection_error_raises(self):
        with mock.patch.object(providers, 'urlopen', side_effect=URLError('refused')):
            with self.assertRaises(ProviderUnavailable):
                OllamaEmbedder().embed(['a'])

    @override_settings(OLLAMA_BASE_URL='file:///etc')
    def test_non_http_url_never_opened(self):
        with mock.patch.object(providers, 'urlopen') as urlopen:
            with self.assertRaises(ProviderUnavailable):
                OllamaEmbedder().embed(['a'])
        urlopen.assert_not_called()


@override_settings(ARIA_FASTEMBED_MODEL='sentence-transformers/all-MiniLM-L6-v2', ARIA_FASTEMBED_CACHE_DIR='')
class FastEmbedEmbedderTests(SimpleTestCase):
    def setUp(self):
        providers._fastembed_model = None
        self.addCleanup(setattr, providers, '_fastembed_model', None)

    def fake_module(self, vectors):
        model = mock.Mock()
        model.embed.side_effect = lambda texts: iter(vectors[:len(texts)])
        module = SimpleNamespace(TextEmbedding=mock.Mock(return_value=model))
        return module, model

    def test_embeds_in_process_and_returns_float_lists(self):
        module, model = self.fake_module([[1] * 384, [0] * 384])
        with mock.patch.dict(sys.modules, {'fastembed': module}):
            vectors = FastEmbedEmbedder().embed(['a', 'b'])
            FastEmbedEmbedder().embed(['c'])
        self.assertEqual(vectors, [[1.0] * 384, [0.0] * 384])
        self.assertIsInstance(vectors[0][0], float)
        module.TextEmbedding.assert_called_once_with(  # loaded once, then reused
            model_name='sentence-transformers/all-MiniLM-L6-v2', cache_dir=None)

    def test_wrong_dimensions_raise(self):
        module, _ = self.fake_module([[1.0] * 768])
        with mock.patch.dict(sys.modules, {'fastembed': module}):
            with self.assertRaises(ProviderUnavailable):
                FastEmbedEmbedder().embed(['a'])

    def test_missing_package_fails_closed(self):
        with mock.patch.dict(sys.modules, {'fastembed': None}):
            with self.assertRaises(ProviderUnavailable):
                FastEmbedEmbedder().embed(['a'])

    def test_model_load_failure_fails_closed(self):
        module = SimpleNamespace(TextEmbedding=mock.Mock(side_effect=OSError('no network to download model')))
        with mock.patch.dict(sys.modules, {'fastembed': module}):
            with self.assertRaises(ProviderUnavailable):
                FastEmbedEmbedder().embed(['a'])
