import json
from unittest import mock
from urllib.error import URLError

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, connection
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from accounts.models import Account
from chatbot import consent, providers, retrieval, views
from chatbot.providers import ProviderUnavailable
from core import ratelimit
from orders.tests.test_views import login as login_only

URL = reverse('chatbot:stream')
SUPPORT = 'rag/documents/support/'


def consent_for(session, provider=None):
    session[consent.SESSION_KEY] = {'provider': provider or settings.ARIA_LLM_PROVIDER,
                                    'at': '2026-12-06T00:00:00+00:00'}


def login(client, account, ai_consent=True):
    """Sign in; by default the visitor has also agreed to the AI service (chatbot/consent.py)."""
    login_only(client, account)
    if ai_consent:
        session = client.session
        consent_for(session)
        session.save()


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
        cache.clear()  # rate limits and stream locks live in the cache
        write_index_meta()
        # the vocabulary is cached per rag_index_meta.updated_at, which now() freezes inside a
        # test transaction; each test builds its own chunks
        retrieval._vocabularies.clear()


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


@mock.patch.object(retrieval, '_embed_question', return_value=[0.0] * 384)
class ChatStreamRequestTests(IndexedTestCase):
    def setUp(self):
        super().setUp()
        self.customer = make_account('cust1')

    def test_anonymous_gets_the_cited_sections_not_a_401(self, _embed):
        # 2026-12-09: guests get the policy sections (GuestPolicyTests), not "Authentication required"
        with mock.patch.object(retrieval, '_search_chunks', return_value=[chunk()]):
            self.assertEqual(post(self.client).status_code, 200)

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
        with mock.patch.object(retrieval, 'get_embedder', return_value=embedder), \
                mock.patch.object(retrieval, '_search_chunks', return_value=[]) as search:
            post(self.client, 'How do I return an item?')
        embedder.embed.assert_called_once_with(['How do I return an item?'])
        self.assertEqual(search.call_args.args[0], [[0.5] * 384])


@mock.patch.object(retrieval, '_embed_question', return_value=[0.0] * 384)
class RoleScopingTests(IndexedTestCase):
    def test_customer_cannot_retrieve_support_documents(self, _embed):
        self.assertNotIn(SUPPORT, retrieval.allowed_source_prefixes(make_account('cust1')))

    def test_staff_and_admin_can_retrieve_support_documents(self, _embed):
        self.assertIn(SUPPORT, retrieval.allowed_source_prefixes(make_account('staff1', 'staff')))
        self.assertIn(SUPPORT, retrieval.allowed_source_prefixes(make_account('admin1', 'admin')))

    def test_customer_search_is_scoped_and_leaked_rows_are_dropped(self, _embed):
        customer = make_account('cust1')
        leaked = chunk(path=SUPPORT + 'refund-decision-guide.md', title='Refund decision guide')
        with mock.patch.object(retrieval, '_search_chunks', return_value=[chunk(), leaked]) as search:
            sources = retrieval.retrieve('refund?', customer).sources
        self.assertNotIn(SUPPORT, search.call_args.args[2])
        self.assertEqual([s['title'] for s in sources], ['Returns and refunds'])


@mock.patch.object(retrieval, '_embed_question', return_value=[0.0] * 384)
@override_settings(ARIA_RAG_MIN_SIMILARITY=0.35, ARIA_RAG_SUGGEST_FLOOR=0.34, ARIA_LLM_PROVIDER='ollama')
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
        with mock.patch.object(retrieval, '_search_chunks', return_value=[]), \
                mock.patch.object(views, 'get_chat_provider') as get_provider:
            self.assert_refused(post(self.client, 'What is the capital of France?'))
        get_provider.assert_not_called()
        chat_urlopen.assert_not_called()

    @mock.patch.object(providers, 'urlopen')
    def test_refuses_when_best_match_is_below_threshold(self, chat_urlopen, _embed):
        weak = [chunk(similarity=0.32), chunk(similarity=0.10)]
        with mock.patch.object(retrieval, '_search_chunks', return_value=weak), \
                mock.patch.object(views, 'get_chat_provider') as get_provider:
            self.assert_refused(post(self.client, 'Can you recommend a stock to buy?'))
        get_provider.assert_not_called()
        chat_urlopen.assert_not_called()

    @override_settings(ARIA_LLM_PROVIDER='claude')
    def test_claude_is_never_called_when_refusing(self, _embed):
        with mock.patch.object(retrieval, '_search_chunks', return_value=[chunk(similarity=0.1)]), \
                mock.patch.object(providers.ClaudeChatProvider, 'stream') as claude_stream:
            self.assert_refused(post(self.client, 'What is the capital of France?'))
        claude_stream.assert_not_called()

    @mock.patch.object(providers, 'urlopen', return_value=FakeOllamaStream(['Within ', '30 days [Returns and refunds].']))
    def test_relevant_source_streams_answer_with_citations(self, _chat, _embed):
        with mock.patch.object(retrieval, '_search_chunks', return_value=[chunk(similarity=0.63), chunk(similarity=0.2)]):
            parsed = events(post(self.client))
        self.assertEqual(parsed[0][0], 'sources')
        self.assertEqual([s['title'] for s in parsed[0][1]['sources']], ['Returns and refunds'])
        # one token event per sentence (the action-claim check, chatbot/claims.py)
        self.assertEqual([e for e, _ in parsed], ['sources', 'token', 'done'])
        self.assertEqual(''.join(d['text'] for e, d in parsed if e == 'token'),
                         'Within 30 days [Returns and refunds].')

    @mock.patch.object(providers, 'urlopen', side_effect=URLError('model crashed'))
    def test_model_failure_mid_request_emits_error_event(self, _chat, _embed):
        with mock.patch.object(retrieval, '_search_chunks', return_value=[chunk()]):
            parsed = events(post(self.client))
        self.assertEqual([e for e, _ in parsed], ['sources', 'error'])

    @override_settings(OLLAMA_BASE_URL='file:///etc')
    @mock.patch.object(providers, 'urlopen')
    def test_non_http_ollama_url_is_never_opened(self, chat_urlopen, _embed):
        # a misconfigured base URL must not make urlopen read local files (bandit B310)
        with mock.patch.object(retrieval, '_search_chunks', return_value=[chunk()]):
            parsed = events(post(self.client))
        self.assertEqual([e for e, _ in parsed], ['sources', 'error'])
        chat_urlopen.assert_not_called()


@mock.patch.object(retrieval, '_embed_question', return_value=[0.0] * 384)
@mock.patch.object(retrieval, '_search_chunks', return_value=[chunk(similarity=0.7)])
@override_settings(ARIA_LLM_PROVIDER='claude', ARIA_LLM_MAX_TOKENS=700)
class ProviderAgnosticStreamTests(IndexedTestCase):
    """The SSE contract is the same whichever chat provider answers."""

    def setUp(self):
        super().setUp()
        login(self.client, make_account('cust1'))

    def test_streams_sources_tokens_done(self, _search, _embed):
        provider = FakeChatProvider(['Within ', '30 days. ', 'Unused items only.'])
        with mock.patch.object(views, 'get_chat_provider', return_value=provider):
            parsed = events(post(self.client, 'How long do I have to return an item?'))
        # released a sentence at a time (chatbot/claims.py)
        self.assertEqual(parsed[1:3], [('token', {'text': 'Within 30 days. '}), ('token', {'text': 'Unused items only.'})])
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
        provider = FakeChatProvider(['Within 30 days. ', 'Unused '], fail_after=2)
        with mock.patch.object(views, 'get_chat_provider', return_value=provider):
            parsed = events(post(self.client))
        # finished sentences were shown; the unfinished, unchecked one is dropped
        self.assertEqual([e for e, _ in parsed], ['sources', 'token', 'error'])
        self.assertEqual(parsed[1], ('token', {'text': 'Within 30 days. '}))
        self.assertNotIn('boom', json.dumps(parsed))  # internal detail never reaches the client

    def test_unexpected_exception_still_ends_with_error_event(self, _search, _embed):
        class Exploding:
            def stream(self, system, messages, max_tokens):
                yield 'Within 30 days. '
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

    def test_short_answer_rules_keep_cite_refuse_and_no_action(self, _search, _embed):
        # task 13: short answers; every earlier rule stays (CLAUDE.md invariants 5 and 6)
        rules = views.SYSTEM_INSTRUCTIONS
        self.assertIn('at most 3 short sentences', rules)
        self.assertIn('direct answer first', rules)
        self.assertIn('Do not quote whole passages', rules)
        self.assertIn('square brackets', rules)
        self.assertIn('could not find the information', rules)
        self.assertIn('Do not invent policies', rules)
        self.assertIn('never claim to have performed an action', rules)
        self.assertIn('refund-risk scores', rules)


def section(path, heading, similarity, content='Items can be returned within 30 days.', title=None):
    return {'source_path': path, 'title': title or path.rsplit('/', 1)[-1], 'heading': heading,
            'content': content, 'similarity': similarity}


@mock.patch.object(retrieval, '_embed_question', return_value=[0.0] * 384)
@override_settings(ARIA_LLM_PROVIDER='claude', ARIA_RAG_TOP_K=5, ARIA_RAG_MIN_SIMILARITY=0.41)
class SourcesAndPromptTests(IndexedTestCase):
    """Sources: one entry per document. Prompt: the best 3 sources, trimmed (retrieval unchanged)."""

    RETURNS = 'rag/documents/shared/returns-and-refunds.md'

    def setUp(self):
        super().setUp()
        login(self.client, make_account('cust1'))

    def ask(self, chunks):
        provider = FakeChatProvider(['Within 30 days [Returns and refunds].'])
        with mock.patch.object(retrieval, '_search_chunks', return_value=chunks), \
                mock.patch.object(views, 'get_chat_provider', return_value=provider):
            parsed = events(post(self.client))
        return parsed, provider

    def test_two_sections_of_one_document_are_one_source_with_both_headings(self, _embed):
        parsed, _ = self.ask([section(self.RETURNS, 'Returns', 0.8, title='Returns and refunds'),
                              section(self.RETURNS, 'Refund timing', 0.7, title='Returns and refunds')])
        self.assertEqual(parsed[0], ('sources', {'sources': [
            {'title': 'Returns and refunds', 'heading': 'Returns · Refund timing', 'path': self.RETURNS}]}))

    def test_same_heading_twice_is_listed_once(self, _embed):
        chunks = [section(self.RETURNS, 'Returns', 0.8), section(self.RETURNS, 'Returns', 0.7)]
        parsed, _ = self.ask(chunks)
        self.assertEqual([s['heading'] for s in parsed[0][1]['sources']], ['Returns'])

    def test_only_the_best_three_sources_reach_the_model_and_are_cited(self, _embed):
        chunks = [section(f'rag/documents/shared/doc-{i}.md', f'H{i}', 0.9 - i / 100, content=f'Fact {i}.')
                  for i in range(5)]
        parsed, provider = self.ask(chunks)
        context = provider.calls[0]['system'][1]
        self.assertIn('Fact 0.', context)
        self.assertIn('Fact 2.', context)
        self.assertNotIn('Fact 3.', context)
        self.assertEqual([s['path'] for s in parsed[0][1]['sources']],
                         [f'rag/documents/shared/doc-{i}.md' for i in range(3)])

    def test_long_excerpts_are_trimmed_at_a_sentence(self, _embed):
        long_text = ('Returns are accepted within 30 days. ' * 40).strip()
        _, provider = self.ask([section(self.RETURNS, 'Returns', 0.8, content=long_text)])
        context = provider.calls[0]['system'][1]
        excerpt = context.split('\n', 2)[-1]
        self.assertLessEqual(len(excerpt), views.MAX_EXCERPT_CHARS)
        self.assertTrue(excerpt.endswith('within 30 days.'))

    def test_trimming_does_not_change_the_refusal_decision(self, _embed):
        # the gate runs on retrieval scores before anything is trimmed: weak sources still refuse
        provider = FakeChatProvider(['nope'])
        with mock.patch.object(retrieval, '_search_chunks', return_value=[section(self.RETURNS, 'R', 0.2)]), \
                mock.patch.object(views, 'get_chat_provider', return_value=provider):
            parsed = events(post(self.client))
        self.assertEqual(parsed[-1], ('done', {'refused': True}))
        self.assertEqual(provider.calls, [])

    def test_customer_sources_never_include_support_documents(self, _embed):
        parsed, _ = self.ask([section('rag/documents/support/refund-review.md', 'Risk', 0.95),
                              section(self.RETURNS, 'Returns', 0.8)])
        self.assertEqual([s['path'] for s in parsed[0][1]['sources']], [self.RETURNS])


@mock.patch.object(retrieval, '_embed_question', return_value=[0.0] * 384)
@mock.patch.object(retrieval, '_search_chunks', return_value=[])
class IdentityHeaderTests(IndexedTestCase):
    """X-Aria-Account says who the session is signed in as now (stale-tab detection on the page)."""

    def test_signed_in_customer(self, _search, _embed):
        account = make_account('andres.roy')
        login(self.client, account)
        response = post(self.client)
        self.assertEqual(response[views.IDENTITY_HEADER], f'{account.pk}|user|andres.roy')

    def test_admin_is_reported_as_admin(self, _search, _embed):
        account = make_account('boss', role='admin')
        login(self.client, account)
        self.assertEqual(post(self.client)[views.IDENTITY_HEADER], f'{account.pk}|admin|boss')

    def test_signed_out_is_guest(self, _search, _embed):
        response = post(self.client)
        self.assertEqual(response[views.IDENTITY_HEADER], 'guest')

    def test_error_responses_carry_it_too(self, _search, _embed):
        account = make_account('cust9')
        login(self.client, account)
        response = post(self.client, '   ')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response[views.IDENTITY_HEADER], f'{account.pk}|user|cust9')

    def test_username_is_header_safe(self, _search, _embed):
        self.assertEqual(views.identity(Account(pk=7, username='zoë ä|x', account_type='user')),
                         '7|user|zo%C3%AB%20%C3%A4%7Cx')
        self.assertEqual(views.identity(None), 'guest')


def one_hot(i, weight=1.0):
    v = [0.0] * 384
    v[i] = weight
    v[383] = (1 - weight ** 2) ** 0.5  # unit length, so cosine with one_hot(i) is `weight`
    return v


def create_chunks_table(cursor):
    """The index tables as rag/ingest_documents.py creates them (rag/README.md DDL)."""
    cursor.execute('CREATE EXTENSION IF NOT EXISTS vector')
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS rag_document_chunks (
            source_path TEXT NOT NULL, chunk_index INTEGER NOT NULL, title TEXT NOT NULL,
            heading TEXT NOT NULL, content TEXT NOT NULL, document_hash TEXT NOT NULL,
            embedding VECTOR(384) NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (source_path, chunk_index))
    """)
    cursor.execute("""
        ALTER TABLE rag_document_chunks ADD COLUMN IF NOT EXISTS search_vector TSVECTOR
          GENERATED ALWAYS AS (
            setweight(to_tsvector('english', title), 'A') ||
            setweight(to_tsvector('english', heading), 'B') ||
            setweight(to_tsvector('english', content), 'C')
          ) STORED
    """)
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_rag_chunks_search ON rag_document_chunks USING GIN (search_vector)')
    cursor.execute('DELETE FROM rag_document_chunks')


def insert_chunk(cursor, path, title, vector, content='text', heading='', index=0):
    cursor.execute(
        "INSERT INTO rag_document_chunks (source_path, chunk_index, title, heading, content, document_hash, "
        "embedding) VALUES (%s, %s, %s, %s, %s, 'h', %s::vector)",
        [path, index, title, heading, content, json.dumps(vector)])


class PgvectorTestCase(IndexedTestCase):
    """Runs the real SQL against pgvector (skipped where the extension isn't installed)."""

    def setUp(self):
        super().setUp()
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
            if cursor.fetchone() is None:
                self.skipTest('pgvector not available on this PostgreSQL server')
            create_chunks_table(cursor)
        self.query = one_hot(0)

    def retrieve(self, question, account):
        with mock.patch.object(retrieval, '_embed_question', return_value=self.query):
            return retrieval.retrieve(question, account)


class PgvectorSearchTests(PgvectorTestCase):
    def setUp(self):
        super().setUp()
        with connection.cursor() as cursor:
            for path, title, vec in [
                ('rag/documents/shared/returns.md', 'Returns', one_hot(0)),
                (SUPPORT + 'refund-decision-guide.md', 'Refund decision guide', one_hot(0)),
                ('rag/documents/customer/catalogue.md', 'Catalogue', one_hot(1)),
            ]:
                insert_chunk(cursor, path, title, vec)

    def titles_for(self, account):
        return [s['title'] for s in self.retrieve('refund?', account).sources]

    def test_customer_never_gets_support_chunks(self):
        self.assertEqual(self.titles_for(make_account('cust1')), ['Returns'])

    def test_staff_gets_support_chunks(self):
        self.assertEqual(sorted(self.titles_for(make_account('staff1', 'staff'))),
                         ['Refund decision guide', 'Returns'])


@override_settings(ARIA_RAG_MIN_SIMILARITY=0.41, ARIA_RAG_SUGGEST_FLOOR=0.30)
class HybridSearchTests(PgvectorTestCase):
    """Full-text scoring, IDF weighting, scoping and the threshold, on real Postgres."""

    def test_word_match_breaks_a_vector_tie_and_title_matches_count_more(self):
        with connection.cursor() as cursor:
            insert_chunk(cursor, 'rag/documents/shared/a.md', 'Shipping', one_hot(0, .5), 'Parcels and carriers.')
            insert_chunk(cursor, 'rag/documents/shared/b.md', 'Warranty coverage', one_hot(0, .5), 'Defects.')
            insert_chunk(cursor, 'rag/documents/shared/c.md', 'Care', one_hot(0, .5), 'Warranty needs service.')
        result = self.retrieve('what is the warranty', make_account('cust1'))
        by_path = {c['source_path'][-4:]: c for c in result.candidates}
        self.assertEqual([c['title'] for c in result.sources], ['Warranty coverage', 'Care', 'Shipping'])
        self.assertEqual(by_path['a.md']['lexical'], 0)
        self.assertGreater(by_path['b.md']['lexical'], by_path['c.md']['lexical'])  # title (A) beats body

    def test_rare_words_weigh_more_than_common_ones(self):
        with connection.cursor() as cursor:
            for i in range(4):
                insert_chunk(cursor, f'rag/documents/shared/common{i}.md', f'Doc {i}', one_hot(5), 'order details')
            insert_chunk(cursor, 'rag/documents/shared/rare.md', 'Doc rare', one_hot(5), 'hydrostatic test')
        result = self.retrieve('order hydrostatic', make_account('cust1'))
        lexical = {c['source_path'].rsplit('/', 1)[1]: c['lexical'] for c in result.candidates}
        self.assertGreater(lexical['rare.md'], 1.5 * lexical['common0.md'])  # log IDF: ~1.8x here

    def test_full_text_branch_is_role_scoped_too(self):
        with connection.cursor() as cursor:
            insert_chunk(cursor, SUPPORT + 'risk.md', 'Risk score', one_hot(7), 'risk score factors')
            insert_chunk(cursor, 'rag/documents/shared/x.md', 'Other', one_hot(8), 'nothing')
        result = self.retrieve('risk score', make_account('cust1'))
        self.assertNotIn(SUPPORT + 'risk.md', [c['source_path'] for c in result.candidates])

    def test_words_alone_cannot_pass_the_threshold(self):
        # invariant 6: a keyword match with an unrelated meaning is at most a suggestion
        with connection.cursor() as cursor:
            insert_chunk(cursor, 'rag/documents/shared/w.md', 'Warranty coverage', one_hot(9),
                         'Warranty secret answer text.')
        result = self.retrieve('warranty', make_account('cust1'))
        self.assertEqual(result.sources, [])
        self.assertEqual(result.suggestions, [{'title': 'Warranty coverage', 'path': 'rag/documents/shared/w.md',
                                               'question': 'Tell me about Warranty coverage'}])

    def test_tsquery_syntax_in_the_question_is_harmless(self):
        with connection.cursor() as cursor:
            insert_chunk(cursor, 'rag/documents/shared/a.md', 'Returns', one_hot(0), 'return policy')
        result = self.retrieve("return & !(x) | 'a':* <-> \\ ;DROP TABLE", make_account('cust1'))
        self.assertEqual([c['title'] for c in result.sources], ['Returns'])

    def test_misspelled_question_is_corrected_against_the_documents(self):
        with connection.cursor() as cursor:
            insert_chunk(cursor, 'rag/documents/shared/a.md', 'Warranty coverage', one_hot(0, .3), 'warranty claims')
        result = self.retrieve('warrenty', make_account('cust1'))
        self.assertEqual(result.query, 'warranty')
        self.assertGreater(result.candidates[0]['lexical'], 0)

    def test_at_most_two_chunks_per_document(self):
        with connection.cursor() as cursor:
            for i in range(4):
                insert_chunk(cursor, 'rag/documents/shared/a.md', 'Returns', one_hot(0), f'part {i}', index=i)
            insert_chunk(cursor, 'rag/documents/shared/b.md', 'Refunds', one_hot(0, .9), 'refunds')
        result = self.retrieve('returns', make_account('cust1'))
        self.assertEqual([c['title'] for c in result.sources], ['Returns', 'Returns', 'Refunds'])


@override_settings(ARIA_LLM_PROVIDER='ollama')
class IndexEmbeddingSpaceTests(TestCase):
    """Index and query must share an embedding space; anything else fails closed (503)."""

    def setUp(self):
        cache.clear()
        login(self.client, make_account('cust1'))

    def ask(self, provider, model_setting):
        """POST a question with the given embedder; returns (response, embed mock, chat-provider mock)."""
        cls = {'ollama': providers.OllamaEmbedder, 'fastembed': providers.FastEmbedEmbedder}[provider]
        setting = {'ollama': 'OLLAMA_EMBED_MODEL', 'fastembed': 'ARIA_FASTEMBED_MODEL'}[provider]
        with override_settings(ARIA_EMBED_PROVIDER=provider, **{setting: model_setting}), \
                mock.patch.object(cls, 'embed', return_value=[[0.0] * 384]) as embed, \
                mock.patch.object(retrieval, '_search_chunks', return_value=[]), \
                mock.patch.object(views, 'get_chat_provider') as chat:
            response = post(self.client)
            if response.streaming:
                b''.join(response.streaming_content)  # finish the stream (frees the per-account lock)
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


@mock.patch.object(retrieval, '_embed_question', return_value=[0.0] * 384)
@override_settings(ARIA_RAG_MIN_SIMILARITY=0.41, ARIA_RAG_SUGGEST_FLOOR=0.30)
class SuggestionTests(IndexedTestCase):
    """A refusal may offer up to 3 near-miss document titles; it never answers from them."""

    def setUp(self):
        super().setUp()
        login(self.client, make_account('cust1'))

    def near_misses(self):
        return [
            chunk('rag/documents/shared/warranty.md', 0.39, 'Warranty coverage'),
            chunk('rag/documents/shared/warranty.md', 0.38, 'Warranty coverage'),
            chunk('rag/documents/shared/servicing.md', 0.35, 'Gear servicing basics'),
            chunk('rag/documents/shared/care.md', 0.33, 'Product care'),
            chunk('rag/documents/shared/tax.md', 0.31, 'Sales tax'),
            chunk('rag/documents/shared/privacy.md', 0.29, 'Privacy policy'),
        ]

    def test_refusal_offers_up_to_three_titles_before_done(self, _embed):
        with mock.patch.object(retrieval, '_search_chunks', return_value=self.near_misses()), \
                mock.patch.object(views, 'get_chat_provider') as get_provider:
            parsed = events(post(self.client, 'is my reg covered'))
        get_provider.assert_not_called()
        self.assertEqual([e for e, _ in parsed], ['sources', 'token', 'suggestions', 'done'])
        self.assertEqual(parsed[0], ('sources', {'sources': []}))
        self.assertEqual(parsed[1], ('token', {'text': views.REFUSAL}))
        self.assertEqual(parsed[2][1], {'suggestions': [
            {'title': 'Warranty coverage', 'question': 'Tell me about Warranty coverage'},
            {'title': 'Gear servicing basics', 'question': 'Tell me about Gear servicing basics'},
            {'title': 'Product care', 'question': 'Tell me about Product care'},
        ]})
        self.assertEqual(parsed[3], ('done', {'refused': True}))
        # titles only: no excerpt text and no file paths reach the client
        body = json.dumps(parsed)
        self.assertNotIn('Items can be returned within 30 days.', body)
        self.assertNotIn('rag/documents', body)

    def test_nothing_near_the_threshold_means_no_suggestions(self, _embed):
        far = [chunk(similarity=0.2), chunk(similarity=0.1)]
        with mock.patch.object(retrieval, '_search_chunks', return_value=far):
            parsed = events(post(self.client, 'What is the capital of France?'))
        self.assertEqual([e for e, _ in parsed], ['sources', 'token', 'done'])

    def test_customer_suggestions_never_name_support_documents(self, _embed):
        leaked = [chunk(SUPPORT + 'staff-refund-procedure-and-risk.md', 0.39, 'Staff refund procedure')]
        with mock.patch.object(retrieval, '_search_chunks', return_value=leaked):
            parsed = events(post(self.client, 'how is risk scored'))
        self.assertNotIn('Staff refund procedure', json.dumps(parsed))

    def test_suggestions_go_with_a_refusal_only(self, _embed):
        mixed = [chunk(similarity=0.7)] + self.near_misses()
        provider = FakeChatProvider(['ok'])
        with mock.patch.object(retrieval, '_search_chunks', return_value=mixed), \
                mock.patch.object(views, 'get_chat_provider', return_value=provider):
            parsed = events(post(self.client))
        self.assertNotIn('suggestions', [e for e, _ in parsed])
        self.assertNotIn('Gear servicing basics', provider.calls[0]['system'][1])  # below threshold: not used


@mock.patch.object(retrieval, '_embed_question', return_value=[0.0] * 384)
@mock.patch.object(retrieval, '_search_chunks', return_value=[chunk(similarity=0.7)])
class ChatLimitTests(IndexedTestCase):
    """H2: per-account/IP rate limit, a daily cap and one open stream per account."""

    def setUp(self):
        super().setUp()
        self.account = make_account('limited')
        login(self.client, self.account)

    def answer(self):
        return mock.patch.object(views, 'get_chat_provider', return_value=FakeChatProvider(['Ok.']))

    @override_settings(ARIA_RATE_LIMITS={'chat': (2, 600)})
    def test_rate_limited_before_retrieval(self, search, _embed):
        with self.answer():
            for _ in range(2):
                events(post(self.client))
            search.reset_mock()
            response = post(self.client)
        self.assertEqual(response.status_code, 429)
        self.assertIn('a lot of questions', response.json()['error'])
        search.assert_not_called()

    @override_settings(ARIA_RATE_LIMITS={'chat': (2, 600)})
    def test_rate_limit_counts_the_account_across_ips(self, _search, _embed):
        with self.answer():
            for ip in ('10.0.0.1', '10.0.0.2'):
                events(self.client.post(URL, data=json.dumps({'message': 'How do I return an item?'}),
                                        content_type='application/json', REMOTE_ADDR=ip))
            other = Client()
            login(other, self.account)
            response = other.post(URL, data=json.dumps({'message': 'Returns?'}),
                                  content_type='application/json', REMOTE_ADDR='10.0.0.3')
        self.assertEqual(response.status_code, 429)

    @override_settings(ARIA_RATE_LIMITS={'chat': (2, 600)})
    def test_consent_round_trip_does_not_count_against_the_limits(self, _search, _embed):
        client = Client()
        login(client, self.account, ai_consent=False)
        with self.answer():
            for _ in range(3):  # three 409s: a count of 3 would exceed the limit of 2
                self.assertEqual(post(client).status_code, 409)
            session = client.session
            consent_for(session)
            session.save()
            for _ in range(2):  # both still allowed, and then counted
                events(post(client))
            self.assertEqual(post(client).status_code, 429)

    @override_settings(ARIA_CHAT_DAILY_LIMIT=2)
    def test_daily_cap_per_account(self, _search, _embed):
        with self.answer():
            for _ in range(2):
                events(post(self.client))
            response = post(self.client)
        self.assertEqual(response.status_code, 429)
        self.assertIn("today's limit", response.json()['error'])

    def test_second_concurrent_stream_is_refused_until_the_first_ends(self, _search, _embed):
        with self.answer():
            first = post(self.client)  # streaming response not consumed yet: still open
            second = post(self.client)
            self.assertEqual(second.status_code, 429)
            self.assertIn('still answering', second.json()['error'])
            events(first)  # reading to the end closes the response, which releases the lock
            third = post(self.client)
        self.assertEqual(third.status_code, 200)

    def test_lock_is_released_when_the_stream_is_closed_unread(self, _search, _embed):
        # a client that disconnects before the first event: Django still closes the response
        lock = ratelimit.Lock('chat-stream:test', 60)
        self.assertTrue(lock.acquire())
        views._LockedStream((text for text in ['never read']), lock).close()
        self.assertTrue(ratelimit.Lock('chat-stream:test', 60).acquire())

    def test_lock_is_released_after_a_refusal_without_a_stream(self, search, _embed):
        search.side_effect = DatabaseError('down')
        self.assertEqual(post(self.client).status_code, 503)
        search.side_effect = None
        with self.answer():
            self.assertEqual(post(self.client).status_code, 200)


@mock.patch.object(retrieval, '_embed_question', return_value=[0.0] * 384)
@override_settings(ARIA_LLM_PROVIDER='ollama')
class GuestPolicyTests(IndexedTestCase):
    """Guests (2026-12-09): the cited policy sections only. Never the model, no consent, no orders,
    no support documents, limited per IP."""

    def test_guest_gets_the_sections_and_the_model_is_never_called(self, _embed):
        provider = FakeChatProvider(['should not be used'])
        with mock.patch.object(retrieval, '_search_chunks', return_value=[chunk()]),                 mock.patch.object(views, 'get_chat_provider', return_value=provider):
            parsed = events(post(self.client, 'what is your refund policy'))
        self.assertEqual(provider.calls, [])
        names = [name for name, _ in parsed]
        self.assertEqual(names, ['sources', 'token', 'excerpts', 'done'])
        self.assertEqual(parsed[1][1]['text'], views.NOTE_GUEST)
        self.assertEqual(parsed[2][1]['excerpts'][0]['text'], 'Items can be returned within 30 days.')
        self.assertEqual(parsed[0][1]['sources'][0]['title'], 'Returns and refunds')
        self.assertTrue(parsed[3][1]['paused'])

    def test_guest_needs_no_consent(self, _embed):
        with mock.patch.object(retrieval, '_search_chunks', return_value=[chunk()]):
            response = post(self.client)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('consent_required', b''.join(response.streaming_content).decode())

    def test_guest_cannot_retrieve_support_documents(self, _embed):
        self.assertNotIn(SUPPORT, retrieval.allowed_source_prefixes(None))
        leaked = chunk(path=SUPPORT + 'refund-decision-guide.md', title='Refund decision guide')
        with mock.patch.object(retrieval, '_search_chunks', return_value=[chunk(), leaked]) as search:
            parsed = events(post(self.client))
        self.assertNotIn(SUPPORT, search.call_args.args[2])
        self.assertNotIn('Refund decision guide', json.dumps(parsed))

    def test_guest_without_a_source_is_refused(self, _embed):
        with mock.patch.object(retrieval, '_search_chunks', return_value=[]):
            parsed = events(post(self.client, 'what is the capital of France'))
        self.assertEqual(parsed[-1], ('done', {'refused': True}))
        self.assertEqual(parsed[1][1]['text'], views.REFUSAL)

    def test_guest_never_sees_order_records(self, _embed):
        with mock.patch.object(retrieval, '_search_chunks', return_value=[chunk()]),                 mock.patch.object(views.order_records, 'lookup') as lookup:
            events(post(self.client, 'where is order AR-000001'))
        lookup.assert_not_called()

    def test_guest_is_rate_limited_per_ip(self, _embed):
        allowed, _window = ratelimit._limit('chat')
        with mock.patch.object(retrieval, '_search_chunks', return_value=[chunk()]):
            for _ in range(allowed):
                self.assertEqual(post(self.client).status_code, 200)
            self.assertEqual(post(self.client).status_code, 429)
