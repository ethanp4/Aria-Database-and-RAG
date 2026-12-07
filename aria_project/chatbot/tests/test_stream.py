import json
from unittest import mock
from urllib.error import URLError

from django.db import connection
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from accounts.models import Account
from chatbot import providers, views
from chatbot.providers import ProviderUnavailable
from orders.tests.test_views import login

URL = reverse('chatbot:stream')
SUPPORT = 'rag/documents/support/'


def make_account(username, role='user'):
    return Account.objects.create(username=username, password_hash='x', account_type=role)


def chunk(path='rag/documents/shared/returns-and-refunds.md', similarity=0.8, title='Returns and refunds'):
    return {'source_path': path, 'title': title, 'heading': 'Returns',
            'content': 'Items can be returned within 30 days.', 'similarity': similarity}


def write_index_meta(embed_model='all-MiniLM-L6-v2', dimensions=384):
    """What rag/ingest_documents.py records after indexing (same DDL)."""
    with connection.cursor() as cursor:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS rag_index_meta (
                id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
                embed_model TEXT NOT NULL,
                dimensions INTEGER NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now())
        """)
        cursor.execute('DELETE FROM rag_index_meta')
        if embed_model is not None:
            cursor.execute('INSERT INTO rag_index_meta (id, embed_model, dimensions) VALUES (1, %s, %s)',
                           [embed_model, dimensions])


@override_settings(ARIA_EMBED_PROVIDER='ollama', OLLAMA_EMBED_MODEL='all-minilm:l6-v2')
class IndexedTestCase(TestCase):
    """The index was built with all-MiniLM-L6-v2, matching the active (Ollama) embedder."""

    def setUp(self):
        super().setUp()
        write_index_meta()


def post(client, message='How do I return an item?'):
    return client.post(URL, data=json.dumps({'message': message}), content_type='application/json')


def events(response):
    """Parse an SSE response into [(event, data), ...]."""
    body = b''.join(response.streaming_content).decode('utf-8')
    parsed = []
    for block in body.strip().split('\n\n'):
        lines = dict(line.split(': ', 1) for line in block.splitlines())
        parsed.append((lines['event'], json.loads(lines['data'])))
    return parsed


class FakeOllamaStream:
    """Stands in for urlopen() on /api/chat: yields NDJSON lines like Ollama does."""

    def __init__(self, pieces):
        lines = [{'message': {'content': p}, 'done': False} for p in pieces]
        lines.append({'message': {'content': ''}, 'done': True})
        self.lines = [json.dumps(line).encode('utf-8') + b'\n' for line in lines]

    def __enter__(self):
        return iter(self.lines)

    def __exit__(self, *exc):
        return False


class FakeChatProvider:
    """Any provider honouring the providers.py contract (used for the Claude path)."""

    def __init__(self, pieces=(), fail_after=None):
        self.pieces = list(pieces)
        self.fail_after = fail_after
        self.calls = []

    def stream(self, system, messages, max_tokens):
        self.calls.append({'system': system, 'messages': messages, 'max_tokens': max_tokens})
        for i, piece in enumerate(self.pieces):
            if self.fail_after is not None and i == self.fail_after:
                raise ProviderUnavailable('boom')
            yield piece
        if self.fail_after is not None and self.fail_after >= len(self.pieces):
            raise ProviderUnavailable('boom')


@mock.patch.object(views, '_embed_question', return_value=[0.0] * 384)
class ChatStreamRequestTests(IndexedTestCase):
    def setUp(self):
        super().setUp()
        self.customer = make_account('cust1')

    def test_anonymous_gets_401(self, _embed):
        self.assertEqual(post(self.client).status_code, 401)

    def test_get_not_allowed(self, _embed):
        login(self.client, self.customer)
        self.assertEqual(self.client.get(URL).status_code, 405)

    def test_rejects_bad_payloads(self, _embed):
        login(self.client, self.customer)
        bad_json = self.client.post(URL, data='not json', content_type='application/json')
        self.assertEqual(bad_json.status_code, 400)
        self.assertEqual(post(self.client, '   ').status_code, 400)
        self.assertEqual(post(self.client, 'x' * (views.MAX_QUESTION_LENGTH + 1)).status_code, 400)

    def test_csrf_token_required(self, _embed):
        client = Client(enforce_csrf_checks=True)
        login(client, self.customer)
        self.assertEqual(post(client).status_code, 403)

    def test_embedder_unavailable_returns_503(self, embed):
        embed.side_effect = ProviderUnavailable('connection refused')
        login(self.client, self.customer)
        self.assertEqual(post(self.client).status_code, 503)


class EmbedderWiringTests(IndexedTestCase):
    """The view embeds through providers.get_embedder(); its failures become a 503."""

    def setUp(self):
        super().setUp()
        login(self.client, make_account('cust1'))

    def test_unreachable_ollama_returns_503(self):
        with mock.patch.object(providers, 'urlopen', side_effect=URLError('connection refused')):
            self.assertEqual(post(self.client).status_code, 503)

    @override_settings(ARIA_EMBED_PROVIDER='nonsense')
    def test_unknown_embed_provider_returns_503(self):
        self.assertEqual(post(self.client).status_code, 503)

    def test_question_is_embedded_with_the_configured_embedder(self):
        embedder = mock.Mock(model_id='all-MiniLM-L6-v2')
        embedder.embed.return_value = [[0.5] * 384]
        with mock.patch.object(views, 'get_embedder', return_value=embedder), \
                mock.patch.object(views, '_search_chunks', return_value=[]) as search:
            post(self.client, 'How do I return an item?')
        embedder.embed.assert_called_once_with(['How do I return an item?'])
        self.assertEqual(search.call_args.args[0], [0.5] * 384)


@mock.patch.object(views, '_embed_question', return_value=[0.0] * 384)
class RoleScopingTests(IndexedTestCase):
    def test_customer_cannot_retrieve_support_documents(self, _embed):
        self.assertNotIn(SUPPORT, views.allowed_source_prefixes(make_account('cust1')))

    def test_staff_and_admin_can_retrieve_support_documents(self, _embed):
        self.assertIn(SUPPORT, views.allowed_source_prefixes(make_account('staff1', 'staff')))
        self.assertIn(SUPPORT, views.allowed_source_prefixes(make_account('admin1', 'admin')))

    def test_customer_search_is_scoped_and_leaked_rows_are_dropped(self, _embed):
        customer = make_account('cust1')
        leaked = chunk(path=SUPPORT + 'refund-decision-guide.md', title='Refund decision guide')
        with mock.patch.object(views, '_search_chunks', return_value=[chunk(), leaked]) as search:
            sources = views._retrieve_sources('refund?', customer)
        self.assertNotIn(SUPPORT, search.call_args.args[1])
        self.assertEqual([s['title'] for s in sources], ['Returns and refunds'])


@mock.patch.object(views, '_embed_question', return_value=[0.0] * 384)
@override_settings(ARIA_RAG_MIN_SIMILARITY=0.35, ARIA_LLM_PROVIDER='ollama')
class RefusalTests(IndexedTestCase):
    """Invariant 6: no relevant source -> refuse, offer a human, never call the model."""

    def setUp(self):
        super().setUp()
        login(self.client, make_account('cust1'))

    def assert_refused(self, response):
        self.assertEqual(response.status_code, 200)
        parsed = events(response)
        self.assertEqual(parsed[0], ('sources', {'sources': []}))
        self.assertEqual(parsed[1], ('token', {'text': views.REFUSAL}))
        self.assertEqual(parsed[2], ('done', {'refused': True}))
        self.assertIn('support team', views.REFUSAL)

    @mock.patch.object(providers, 'urlopen')
    def test_refuses_when_index_returns_nothing(self, chat_urlopen, _embed):
        with mock.patch.object(views, '_search_chunks', return_value=[]), \
                mock.patch.object(views, 'get_chat_provider') as get_provider:
            self.assert_refused(post(self.client, 'What is the capital of France?'))
        get_provider.assert_not_called()
        chat_urlopen.assert_not_called()

    @mock.patch.object(providers, 'urlopen')
    def test_refuses_when_best_match_is_below_threshold(self, chat_urlopen, _embed):
        weak = [chunk(similarity=0.32), chunk(similarity=0.10)]
        with mock.patch.object(views, '_search_chunks', return_value=weak), \
                mock.patch.object(views, 'get_chat_provider') as get_provider:
            self.assert_refused(post(self.client, 'Can you recommend a stock to buy?'))
        get_provider.assert_not_called()
        chat_urlopen.assert_not_called()

    @override_settings(ARIA_LLM_PROVIDER='claude')
    def test_claude_is_never_called_when_refusing(self, _embed):
        with mock.patch.object(views, '_search_chunks', return_value=[chunk(similarity=0.1)]), \
                mock.patch.object(providers.ClaudeChatProvider, 'stream') as claude_stream:
            self.assert_refused(post(self.client, 'What is the capital of France?'))
        claude_stream.assert_not_called()

    @mock.patch.object(providers, 'urlopen', return_value=FakeOllamaStream(['Within ', '30 days [Returns and refunds].']))
    def test_relevant_source_streams_answer_with_citations(self, _chat, _embed):
        with mock.patch.object(views, '_search_chunks', return_value=[chunk(similarity=0.63), chunk(similarity=0.2)]):
            parsed = events(post(self.client))
        self.assertEqual(parsed[0][0], 'sources')
        self.assertEqual([s['title'] for s in parsed[0][1]['sources']], ['Returns and refunds'])
        self.assertEqual([e for e, _ in parsed], ['sources', 'token', 'token', 'done'])
        self.assertEqual(''.join(d['text'] for e, d in parsed if e == 'token'),
                         'Within 30 days [Returns and refunds].')

    @mock.patch.object(providers, 'urlopen', side_effect=URLError('model crashed'))
    def test_model_failure_mid_request_emits_error_event(self, _chat, _embed):
        with mock.patch.object(views, '_search_chunks', return_value=[chunk()]):
            parsed = events(post(self.client))
        self.assertEqual([e for e, _ in parsed], ['sources', 'error'])

    @override_settings(OLLAMA_BASE_URL='file:///etc')
    @mock.patch.object(providers, 'urlopen')
    def test_non_http_ollama_url_is_never_opened(self, chat_urlopen, _embed):
        # a misconfigured base URL must not make urlopen read local files (bandit B310)
        with mock.patch.object(views, '_search_chunks', return_value=[chunk()]):
            parsed = events(post(self.client))
        self.assertEqual([e for e, _ in parsed], ['sources', 'error'])
        chat_urlopen.assert_not_called()


@mock.patch.object(views, '_embed_question', return_value=[0.0] * 384)
@mock.patch.object(views, '_search_chunks', return_value=[chunk(similarity=0.7)])
@override_settings(ARIA_LLM_PROVIDER='claude', ARIA_LLM_MAX_TOKENS=700)
class ProviderAgnosticStreamTests(IndexedTestCase):
    """The SSE contract is the same whichever chat provider answers."""

    def setUp(self):
        super().setUp()
        login(self.client, make_account('cust1'))

    def test_streams_sources_tokens_done(self, _search, _embed):
        provider = FakeChatProvider(['Within ', '30 days.'])
        with mock.patch.object(views, 'get_chat_provider', return_value=provider):
            parsed = events(post(self.client, 'How long do I have to return an item?'))
        self.assertEqual([e for e, _ in parsed], ['sources', 'token', 'token', 'done'])
        self.assertEqual(parsed[-1], ('done', {}))
        call = provider.calls[0]
        self.assertEqual(call['messages'], [{'role': 'user', 'content': 'How long do I have to return an item?'}])
        self.assertEqual(call['max_tokens'], 700)

    def test_system_prompt_keeps_stable_instructions_first(self, _search, _embed):
        # instructions are the cacheable prefix; the per-question excerpts come after
        provider = FakeChatProvider(['ok'])
        with mock.patch.object(views, 'get_chat_provider', return_value=provider):
            events(post(self.client))
        system = provider.calls[0]['system']
        self.assertEqual(system[0], views.SYSTEM_INSTRUCTIONS)
        self.assertIn('Items can be returned within 30 days.', system[1])

    def test_no_action_rule_in_every_prompt(self, _search, _embed):
        # invariant 5: the model is told it cannot act; providers expose no tools
        self.assertIn('cannot place, change, cancel, or refund orders', views.SYSTEM_INSTRUCTIONS)
        self.assertIn('never claim to have performed an action', views.SYSTEM_INSTRUCTIONS)

    def test_failure_mid_stream_emits_error_event(self, _search, _embed):
        provider = FakeChatProvider(['Within '], fail_after=1)
        with mock.patch.object(views, 'get_chat_provider', return_value=provider):
            parsed = events(post(self.client))
        self.assertEqual([e for e, _ in parsed], ['sources', 'token', 'error'])
        self.assertNotIn('boom', json.dumps(parsed))  # internal detail never reaches the client

    def test_unexpected_exception_still_ends_with_error_event(self, _search, _embed):
        class Exploding:
            def stream(self, system, messages, max_tokens):
                yield 'Within '
                raise RuntimeError('secret internal detail')

        with mock.patch.object(views, 'get_chat_provider', return_value=Exploding()), \
                self.assertLogs('chatbot.views', level='ERROR') as logs:
            parsed = events(post(self.client))
        self.assertEqual([e for e, _ in parsed], ['sources', 'token', 'error'])
        self.assertIn('RuntimeError', logs.output[0])
        self.assertNotIn('secret internal detail', ''.join(logs.output) + json.dumps(parsed))

    def test_missing_api_key_emits_error_event(self, _search, _embed):
        with mock.patch.dict('os.environ', {'ANTHROPIC_API_KEY': ''}):
            parsed = events(post(self.client))
        self.assertEqual([e for e, _ in parsed], ['sources', 'error'])


class PgvectorSearchTests(IndexedTestCase):
    """Runs the real SQL against pgvector (skipped where the extension isn't installed)."""

    def setUp(self):
        super().setUp()
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
            if cursor.fetchone() is None:
                self.skipTest('pgvector not available on this PostgreSQL server')

        def one_hot(i):
            v = [0.0] * 384
            v[i] = 1.0
            return json.dumps(v)

        with connection.cursor() as cursor:
            cursor.execute('CREATE EXTENSION IF NOT EXISTS vector')
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS rag_document_chunks (
                    source_path TEXT NOT NULL, chunk_index INTEGER NOT NULL, title TEXT NOT NULL,
                    heading TEXT NOT NULL, content TEXT NOT NULL, document_hash TEXT NOT NULL,
                    embedding VECTOR(384) NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (source_path, chunk_index))
            """)
            cursor.execute('DELETE FROM rag_document_chunks')
            for path, title, vec in [
                ('rag/documents/shared/returns.md', 'Returns', one_hot(0)),
                (SUPPORT + 'refund-decision-guide.md', 'Refund decision guide', one_hot(0)),
                ('rag/documents/customer/catalogue.md', 'Catalogue', one_hot(1)),
            ]:
                cursor.execute(
                    "INSERT INTO rag_document_chunks VALUES (%s, 0, %s, '', 'text', 'h', %s::vector, now())",
                    [path, title, vec])
        self.query = [1.0] + [0.0] * 383

    def titles_for(self, account):
        with mock.patch.object(views, '_embed_question', return_value=self.query):
            return [s['title'] for s in views._retrieve_sources('refund?', account)]

    def test_customer_never_gets_support_chunks(self):
        self.assertEqual(self.titles_for(make_account('cust1')), ['Returns'])

    def test_staff_gets_support_chunks(self):
        self.assertEqual(sorted(self.titles_for(make_account('staff1', 'staff'))),
                         ['Refund decision guide', 'Returns'])


@override_settings(ARIA_LLM_PROVIDER='ollama')
class IndexEmbeddingSpaceTests(TestCase):
    """Index and query must share an embedding space; anything else fails closed (503)."""

    def setUp(self):
        login(self.client, make_account('cust1'))

    def ask(self, provider, model_setting):
        """POST a question with the given embedder; returns (response, embed mock, chat-provider mock)."""
        cls = {'ollama': providers.OllamaEmbedder, 'fastembed': providers.FastEmbedEmbedder}[provider]
        setting = {'ollama': 'OLLAMA_EMBED_MODEL', 'fastembed': 'ARIA_FASTEMBED_MODEL'}[provider]
        with override_settings(ARIA_EMBED_PROVIDER=provider, **{setting: model_setting}), \
                mock.patch.object(cls, 'embed', return_value=[[0.0] * 384]) as embed, \
                mock.patch.object(views, '_search_chunks', return_value=[]), \
                mock.patch.object(views, 'get_chat_provider') as chat:
            response = post(self.client)
        return response, embed, chat

    def assert_fails_closed(self, provider='ollama', model_setting='all-minilm:l6-v2'):
        with self.assertLogs('chatbot.views', level='WARNING') as logs:
            response, embed, chat = self.ask(provider, model_setting)
        self.assertEqual(response.status_code, 503)
        embed.assert_not_called()
        chat.assert_not_called()
        self.assertIn('re-index required', ''.join(logs.output))

    def test_matching_ids_search_normally(self):
        write_index_meta('all-MiniLM-L6-v2')
        for provider, model in (('ollama', 'all-minilm:l6-v2'),
                                ('fastembed', 'sentence-transformers/all-MiniLM-L6-v2')):
            response, embed, _ = self.ask(provider, model)
            self.assertEqual(response.status_code, 200, provider)
            embed.assert_called_once()

    def test_index_built_with_another_model_fails_closed(self):
        write_index_meta('nomic-embed-text')
        self.assert_fails_closed()

    def test_active_embedder_switched_to_another_model_fails_closed(self):
        write_index_meta('all-MiniLM-L6-v2')
        self.assert_fails_closed('ollama', 'mxbai-embed-large')

    def test_missing_meta_table_fails_closed(self):
        self.assert_fails_closed()

    def test_empty_meta_table_fails_closed(self):
        write_index_meta(None)
        self.assert_fails_closed()

    def test_wrong_recorded_dimensions_fail_closed(self):
        write_index_meta('all-MiniLM-L6-v2', dimensions=768)
        self.assert_fails_closed()
