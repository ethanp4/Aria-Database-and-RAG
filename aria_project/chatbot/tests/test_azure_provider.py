"""Azure OpenAI chat provider (chatbot/providers.py, ARIA_LLM_PROVIDER=azure). No network: the
request (providers._azure_urlopen, or the HTTPS handler under the real opener) is mocked
everywhere, and the key below is a placeholder, never a real one."""
import http.client
import io
import json
import traceback
from email.message import Message
from unittest import mock
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from chatbot import budget, claims, consent, providers, retrieval
from chatbot.management.commands.rag_eval import Command as RagEvalCommand
from chatbot.providers import (
    TRUNCATION_NOTE, AzureDeadlinePassed, AzureOpenAIChatProvider, ProviderUnavailable, azure_endpoint,
    check_azure_config, get_chat_provider,
)
from chatbot.retrieval import Retrieval
from chatbot.tests.test_stream import IndexedTestCase, chunk, events, login, make_account, post

FAKE_KEY = 'fake-azure-key-0000-not-real'
KEY_ENV = {'ARIA_AZURE_OPENAI_API_KEY': FAKE_KEY}
ENDPOINT = 'https://example-resource.openai.azure.com/'
AZURE = dict(ARIA_LLM_PROVIDER='azure', ARIA_AZURE_OPENAI_ENDPOINT=ENDPOINT, ARIA_AZURE_OPENAI_DEPLOYMENT='aria-chat',
             ARIA_AZURE_OPENAI_API_VERSION='2024-10-21', ARIA_AZURE_OPENAI_MODEL='gpt-4.1-mini',
             ARIA_AZURE_OPENAI_TIMEOUT=30.0, ARIA_AZURE_OPENAI_DEADLINE_SECONDS=90.0,
             ARIA_CHAT_STREAM_LOCK_SECONDS=180)


def delta(text=None, finish=None, **extra):
    choice = {'index': 0, 'delta': {} if text is None else {'content': text}, 'finish_reason': finish, **extra}
    return {'id': 'chatcmpl-1', 'object': 'chat.completion.chunk', 'choices': [choice]}


class FakeSSE:
    """Stands in for the urlopen() response: SSE lines as Azure sends them."""

    def __init__(self, chunks, done=True, raw=()):
        lines = [b': keep-alive\n', b'\n']
        for item in chunks:
            lines += [b'data: ' + json.dumps(item).encode('utf-8') + b'\n', b'\n']
        lines += [line.encode('utf-8') for line in raw]
        if done:
            lines += [b'data: [DONE]\n', b'\n']
        self.lines = lines
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False

    def readline(self, size=-1):
        if not hasattr(self, '_iter'):
            self._iter = iter(self.lines)
        line = next(self._iter, b'')
        return line if size is None or size < 0 else line[:size]


def http_error(status, body=None, headers=None):
    message = Message()
    for name, value in (headers or {}).items():
        message[name] = value
    data = json.dumps(body).encode('utf-8') if body is not None else b''
    return HTTPError(f'{ENDPOINT}openai/deployments/aria-chat/chat/completions', status, 'error', message,
                     io.BytesIO(data))


def answer(*pieces, finish='stop'):
    """A normal stream: a role-only first chunk, a prompt-filter chunk with no choices, the pieces,
    an empty delta, then the finish reason."""
    return FakeSSE([
        {'choices': [], 'prompt_filter_results': [{'prompt_index': 0, 'content_filter_results': {}}]},
        {'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': ''}, 'finish_reason': None}]},
        *[delta(p) for p in pieces],
        delta(),
        delta(finish=finish),
    ])


def run(response, system=('Rules.', 'Excerpts.'), max_tokens=350):
    """(pieces, urlopen mock) for one stream with urlopen returning/raising `response`."""
    kwargs = {'side_effect': response} if isinstance(response, (list, Exception)) else {'return_value': response}
    with mock.patch.object(providers, '_azure_urlopen', **kwargs) as urlopen, \
            mock.patch.object(providers.time, 'sleep') as sleep, mock.patch.dict('os.environ', KEY_ENV):
        pieces = list(AzureOpenAIChatProvider().stream(list(system), [{'role': 'user', 'content': 'Q?'}], max_tokens))
    urlopen.sleep = sleep
    return pieces, urlopen


@override_settings(**AZURE)
class AzureStreamTests(SimpleTestCase):
    def test_streams_text_and_skips_empty_deltas_and_filter_only_chunks(self):
        pieces, _ = run(answer('Within ', '30 days', ' [Returns and refunds].'))
        self.assertEqual(pieces, ['Within ', '30 days', ' [Returns and refunds].'])

    def test_request_shape(self):
        _, urlopen = run(answer('ok'), max_tokens=512)
        request = urlopen.call_args.args[0]
        self.assertEqual(urlopen.call_args.args[1], 30.0)  # below the 90 s deadline
        self.assertEqual(request.get_method(), 'POST')
        self.assertEqual(request.full_url, 'https://example-resource.openai.azure.com/openai/deployments/aria-chat'
                                           '/chat/completions?api-version=2024-10-21')
        headers = {name.lower(): value for name, value in request.header_items()}
        self.assertEqual(headers['api-key'], FAKE_KEY)
        self.assertEqual(headers['content-type'], 'application/json')
        body = json.loads(request.data)
        self.assertEqual(body['messages'], [{'role': 'system', 'content': 'Rules.\n\nExcerpts.'},
                                            {'role': 'user', 'content': 'Q?'}])
        self.assertIs(body['stream'], True)
        self.assertEqual(body['max_tokens'], 512)
        self.assertEqual(body['temperature'], 0.2)
        # invariant 5: no tools or functions, so the model can only write text
        for forbidden in ('tools', 'tool_choice', 'functions', 'function_call'):
            self.assertNotIn(forbidden, body)

    def test_answer_cut_at_max_tokens_gets_the_note(self):
        pieces, _ = run(answer('Returns are accepted within', finish='length'))
        self.assertEqual(pieces, ['Returns are accepted within', TRUNCATION_NOTE])

    def test_finish_in_the_same_chunk_as_text(self):
        pieces, _ = run(FakeSSE([delta('Within 30 days.', finish='stop')]))
        self.assertEqual(pieces, ['Within 30 days.'])

    def test_content_filter_finish_is_an_error_and_its_text_is_not_returned(self):
        stream = FakeSSE([delta('Within '), delta('filtered words', finish='content_filter')])
        received = []
        with mock.patch.object(providers, '_azure_urlopen', return_value=stream), mock.patch.dict('os.environ', KEY_ENV):
            with self.assertRaisesMessage(ProviderUnavailable, 'content filter'):
                for piece in AzureOpenAIChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 350):
                    received.append(piece)
        self.assertNotIn('filtered words', ''.join(received))

    def test_filtered_content_annotation_is_an_error(self):
        flagged = delta('bad', content_filter_results={'violence': {'filtered': True, 'severity': 'high'}})
        with self.assertRaises(ProviderUnavailable):
            run(FakeSSE([flagged, delta(finish='stop')]))

    def test_unfiltered_annotations_pass(self):
        clean = delta('Hi.', content_filter_results={'hate': {'filtered': False, 'severity': 'safe'}})
        self.assertEqual(run(FakeSSE([clean, delta(finish='stop')]))[0], ['Hi.'])

    def test_stream_cut_before_a_finish_reason_is_an_error(self):
        for stream in (FakeSSE([delta('Within 30')], done=False), FakeSSE([delta('Within 30')], done=True)):
            with self.subTest(done=stream.lines[-2:]):
                with self.assertRaisesMessage(ProviderUnavailable, 'before the answer was complete'):
                    run(stream)

    def test_bad_json_and_error_chunks_are_errors(self):
        for stream in (FakeSSE([], done=False, raw=['data: {not json\n']),
                       FakeSSE([delta('Hi'), {'error': {'message': 'server overloaded'}}]),
                       FakeSSE([delta(finish='tool_calls')])):
            with self.subTest(lines=stream.lines[2:4]):
                with self.assertRaises(ProviderUnavailable):
                    run(stream)

    def test_read_timeout_mid_stream_is_an_error(self):
        class Broken(FakeSSE):
            def readline(self, size=-1):
                if not hasattr(self, 'sent'):
                    self.sent = True
                    return b'data: ' + json.dumps(delta('Hi')).encode() + b'\n'
                raise TimeoutError('read timed out')

        with self.assertRaisesMessage(ProviderUnavailable, 'TimeoutError'):
            run(Broken([]))

    def test_nothing_is_sent_before_iteration(self):
        with mock.patch.object(providers, '_azure_urlopen') as urlopen, mock.patch.dict('os.environ', KEY_ENV):
            AzureOpenAIChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 350)
        urlopen.assert_not_called()

    def test_closing_the_stream_closes_the_response(self):
        # Ask Aria's wording call cancels by closing the generator (assistant/phrasing.py)
        response = answer('Within ', '30 days.')
        with mock.patch.object(providers, '_azure_urlopen', return_value=response), mock.patch.dict('os.environ', KEY_ENV):
            stream = AzureOpenAIChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 350)
            self.assertEqual(next(stream), 'Within ')
            stream.close()
        self.assertTrue(response.closed)

    def test_selected_by_name(self):
        self.assertIsInstance(get_chat_provider(), AzureOpenAIChatProvider)


@override_settings(**AZURE)
class AzureHttpErrorTests(SimpleTestCase):
    def test_auth_and_client_errors_fail_at_once(self):
        for status in (400, 401, 403, 404):
            with self.subTest(status=status):
                with self.assertRaisesMessage(ProviderUnavailable, f'HTTP {status}'):
                    run(http_error(status, {'error': {'code': 'Unauthorized', 'message': 'Access denied'}}))

    def test_prompt_rejected_by_the_content_filter_names_the_code(self):
        error = http_error(400, {'error': {'code': 'content_filter', 'message': 'The response was filtered'}})
        with self.assertRaisesMessage(ProviderUnavailable, 'HTTP 400 (content_filter)'):
            run(error)

    def test_throttling_and_server_errors_are_retried(self):
        for status in (429, 500, 503):
            with self.subTest(status=status):
                pieces, urlopen = run([http_error(status, headers={'retry-after-ms': '10'}), answer('ok')])
                self.assertEqual(pieces, ['ok'])
                self.assertEqual(urlopen.call_count, 2)
                urlopen.sleep.assert_called_once_with(0.01)

    def test_gives_up_after_three_attempts(self):
        with mock.patch.object(providers, '_azure_urlopen', side_effect=[http_error(429) for _ in range(5)]) as urlopen, \
                mock.patch.object(providers.time, 'sleep') as sleep, mock.patch.dict('os.environ', KEY_ENV):
            with self.assertRaisesMessage(ProviderUnavailable, 'HTTP 429'):
                list(AzureOpenAIChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 350))
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.5, 1.0])

    def test_a_long_retry_after_gives_up_instead_of_holding_the_worker(self):
        with mock.patch.object(providers, '_azure_urlopen', side_effect=[http_error(429, headers={'retry-after': '60'})]) \
                as urlopen, mock.patch.object(providers.time, 'sleep') as sleep, \
                mock.patch.dict('os.environ', KEY_ENV):
            with self.assertRaises(ProviderUnavailable):
                list(AzureOpenAIChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 350))
        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_called()

    def test_network_errors_are_retried_then_fail(self):
        with mock.patch.object(providers, '_azure_urlopen', side_effect=URLError('refused')) as urlopen, \
                mock.patch.object(providers.time, 'sleep'), mock.patch.dict('os.environ', KEY_ENV):
            with self.assertRaisesMessage(ProviderUnavailable, 'URLError'):
                list(AzureOpenAIChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 350))
        self.assertEqual(urlopen.call_count, 3)

    def test_the_key_never_appears_in_errors_or_tracebacks(self):
        for failure in (http_error(401, {'error': {'code': '401', 'message': 'Access denied due to invalid key'}}),
                        [http_error(503)] * 3, URLError('refused'), FakeSSE([delta('Hi')], done=False)):
            with self.subTest(failure=type(failure).__name__):
                with self.assertRaises(ProviderUnavailable) as caught:
                    run(failure)
                text = str(caught.exception) + repr(caught.exception) + ''.join(
                    traceback.format_exception(caught.exception))
                self.assertNotIn(FAKE_KEY, text)
                self.assertIsNone(caught.exception.__cause__)


class AzureEndpointTests(SimpleTestCase):
    def test_accepts_azure_openai_hosts(self):
        for value, expected in (
                ('https://example-resource-0001.openai.azure.com/',
                 'https://example-resource-0001.openai.azure.com'),
                ('https://my-res.openai.azure.com', 'https://my-res.openai.azure.com'),
                ('  https://My-Res.cognitiveservices.azure.com/  ', 'https://my-res.cognitiveservices.azure.com'),
                ('https://my-res.openai.azure.com:443/', 'https://my-res.openai.azure.com')):
            with self.subTest(value=value):
                self.assertEqual(azure_endpoint(value), expected)

    def test_refuses_anything_else(self):
        for value in ('', 'my-res.openai.azure.com', 'http://my-res.openai.azure.com/',
                      'https://evil.example.com/', 'https://openai.azure.com/',
                      'https://my-res.openai.azure.com.evil.example/', 'https://a.b.openai.azure.com/',
                      'https://evil.example/?x=.openai.azure.com', 'https://user:pw@my-res.openai.azure.com/',
                      'https://my-res.openai.azure.com:8443/', 'https://my-res.openai.azure.com/openai/v1/',
                      'https://my-res.openai.azure.com/#frag', 'file:///etc/passwd',
                      'https://my-res.openai.azure.com:bad/', 'https://-bad-.openai.azure.com/'):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    azure_endpoint(value)

    @override_settings(**{**AZURE, 'ARIA_AZURE_OPENAI_ENDPOINT': 'https://attacker.example.com/'})
    def test_a_bad_endpoint_is_never_opened(self):
        with mock.patch.object(providers, '_azure_urlopen') as urlopen, mock.patch.dict('os.environ', KEY_ENV):
            with self.assertRaisesMessage(ProviderUnavailable, 'not configured'):
                list(AzureOpenAIChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 350))
        urlopen.assert_not_called()

    @override_settings(**{**AZURE, 'ARIA_AZURE_OPENAI_DEPLOYMENT': '../../evil'})
    def test_a_bad_deployment_name_is_never_sent(self):
        with mock.patch.object(providers, '_azure_urlopen') as urlopen, mock.patch.dict('os.environ', KEY_ENV):
            with self.assertRaises(ProviderUnavailable):
                list(AzureOpenAIChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 350))
        urlopen.assert_not_called()

    @override_settings(**AZURE)
    def test_missing_key_fails_closed_without_a_request(self):
        with mock.patch.object(providers, '_azure_urlopen') as urlopen, \
                mock.patch.dict('os.environ', {'ARIA_AZURE_OPENAI_API_KEY': '  '}):
            with self.assertRaisesMessage(ProviderUnavailable, 'ARIA_AZURE_OPENAI_API_KEY is not set'):
                list(AzureOpenAIChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 350))
        urlopen.assert_not_called()


class AzureStartupCheckTests(SimpleTestCase):
    @override_settings(**AZURE)
    def test_complete_configuration_starts(self):
        with mock.patch.dict('os.environ', KEY_ENV):
            check_azure_config()

    @override_settings(**{**AZURE, 'ARIA_AZURE_OPENAI_ENDPOINT': ''})
    def test_missing_endpoint_or_key_stops_startup(self):
        with mock.patch.dict('os.environ', {'ARIA_AZURE_OPENAI_API_KEY': ''}):
            with self.assertRaises(ImproperlyConfigured) as caught:
                check_azure_config()
        message = str(caught.exception)
        self.assertIn('ARIA_AZURE_OPENAI_ENDPOINT', message)
        self.assertIn('ARIA_AZURE_OPENAI_API_KEY is not set', message)

    @override_settings(**{**AZURE, 'ARIA_AZURE_OPENAI_ENDPOINT': 'http://localhost:8080/'})
    def test_unsafe_endpoint_stops_startup_and_the_key_is_not_in_the_message(self):
        with mock.patch.dict('os.environ', KEY_ENV), self.assertRaises(ImproperlyConfigured) as caught:
            check_azure_config()
        self.assertNotIn(FAKE_KEY, str(caught.exception))

    @override_settings(ARIA_LLM_PROVIDER='ollama', ARIA_AZURE_OPENAI_ENDPOINT='')
    def test_other_providers_need_no_azure_settings(self):
        with mock.patch.dict('os.environ', {'ARIA_AZURE_OPENAI_API_KEY': ''}):
            check_azure_config()


@override_settings(**AZURE)
class AzureConsentInfoTests(SimpleTestCase):
    def test_names_microsoft_the_model_and_no_retention_claim(self):
        info = consent.provider_info()
        self.assertEqual(info['name'], 'azure')
        self.assertTrue(info['external'])
        self.assertEqual(info['label'], 'Microsoft Azure OpenAI (gpt-4.1-mini)')
        self.assertIn('processed by Microsoft', info['where'])
        # ruling R10: no retention period is stated unless documented
        for claim in ('days', 'deleted', 'retain', 'never stored', 'not stored'):
            self.assertNotIn(claim, info['where'].lower())

    @override_settings(ARIA_AZURE_OPENAI_MODEL='gpt-4.1')
    def test_label_follows_the_configured_model(self):
        self.assertEqual(consent.provider_info()['label'], 'Microsoft Azure OpenAI (gpt-4.1)')


@mock.patch.object(retrieval, '_embed_question', return_value=[0.0] * 384)
@mock.patch.object(retrieval, '_search_chunks', return_value=[chunk(similarity=0.7)])
@override_settings(**AZURE, ARIA_LLM_DAILY_CALLS=5)
class AzureThroughTheChatViewTests(IndexedTestCase):
    """The same guardrails as Claude: consent, the daily cap, the action-claim filter, error events."""

    def setUp(self):
        super().setUp()
        self.env = mock.patch.dict('os.environ', KEY_ENV)
        self.env.start()
        self.addCleanup(self.env.stop)

    def ask(self, response):
        with mock.patch.object(providers, '_azure_urlopen', return_value=response) as urlopen:
            reply = post(self.client)
            parsed = events(reply) if reply.status_code == 200 else reply.json()
        return reply.status_code, parsed, urlopen

    def test_answer_streams_with_citations(self, _search, _embed):
        login(self.client, make_account('azure-cust'))
        status, parsed, urlopen = self.ask(answer('Within ', '30 days [Returns and refunds].'))
        self.assertEqual(status, 200)
        self.assertEqual([e for e, _ in parsed], ['sources', 'token', 'done'])
        self.assertEqual(parsed[1][1]['text'], 'Within 30 days [Returns and refunds].')
        self.assertEqual(budget.calls_today(), 1)  # the call took one of today's slots

    def test_no_consent_means_no_request(self, _search, _embed):
        login(self.client, make_account('azure-cust'), ai_consent=False)
        status, body, urlopen = self.ask(answer('ok'))
        self.assertEqual(status, 409)
        self.assertEqual(body['provider']['name'], 'azure')
        urlopen.assert_not_called()

    @override_settings(ARIA_LLM_DAILY_CALLS=0)
    def test_at_the_daily_cap_azure_is_not_called(self, _search, _embed):
        login(self.client, make_account('azure-cust'))
        status, parsed, urlopen = self.ask(answer('ok'))
        self.assertEqual(parsed[-1], ('done', {'paused': True}))
        urlopen.assert_not_called()

    def test_a_claimed_action_is_replaced(self, _search, _embed):
        login(self.client, make_account('azure-cust'))
        _, parsed, _ = self.ask(answer('Refunds go to your card [Returns and refunds]. ', "I've refunded your order."))
        text = ''.join(d['text'] for e, d in parsed if e == 'token')
        self.assertNotIn('refunded your order', text)
        self.assertIn(claims.NO_ACTIONS_LINE, text)

    def test_content_filter_ends_with_the_standard_error(self, _search, _embed):
        login(self.client, make_account('azure-cust'))
        stream = FakeSSE([delta('Within 30 days. '), delta('unsafe text', finish='content_filter')])
        with self.assertLogs('chatbot.views', 'WARNING') as logs:
            _, parsed, _ = self.ask(stream)
        self.assertEqual((parsed[0][0], parsed[-1][0]), ('sources', 'error'))
        self.assertEqual(parsed[-1][1], {'message': 'The model could not complete the response.'})
        self.assertNotIn('unsafe text', json.dumps(parsed))
        self.assertNotIn(FAKE_KEY, ''.join(logs.output))

    def test_auth_failure_is_an_error_event_and_the_key_is_not_logged(self, _search, _embed):
        login(self.client, make_account('azure-cust'))
        with mock.patch.object(providers, '_azure_urlopen', side_effect=http_error(401)), \
                self.assertLogs('chatbot.views', 'WARNING') as logs:
            parsed = events(post(self.client))
        self.assertEqual([e for e, _ in parsed], ['sources', 'error'])
        self.assertIn('HTTP 401', ''.join(logs.output))
        self.assertNotIn(FAKE_KEY, ''.join(logs.output) + json.dumps(parsed))


@override_settings(**AZURE)
class AzureRagEvalTests(SimpleTestCase):
    def test_rag_eval_with_model_runs_on_azure(self):
        sources = [{'source_path': 'rag/documents/shared/returns.md', 'title': 'Returns and refunds', 'heading': '',
                    'content': 'Within 30 days.', 'similarity': 0.8, 'score': 0.8}]
        command = RagEvalCommand(stdout=io.StringIO())
        with mock.patch.object(providers, '_azure_urlopen', return_value=answer('Within 30 days [Returns and refunds].')), \
                mock.patch.dict('os.environ', KEY_ENV):
            command._with_model([{'id': 'q1', 'question': 'How long?'}], {'q1': Retrieval(sources=sources)})
        self.assertIn('answers citing a retrieved source: 1/1', command.stdout.getvalue())


class FakeClock:
    """providers._clock() stand-in: time moves only when a test says so."""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def stream_with(response_or_effect, clock=None):
    """(pieces or the exception, urlopen mock, sleep mock) for one stream."""
    kwargs = ({'side_effect': response_or_effect} if callable(response_or_effect) or isinstance(
        response_or_effect, (list, Exception)) else {'return_value': response_or_effect})
    with mock.patch.object(providers, '_azure_urlopen', **kwargs) as urlopen, \
            mock.patch.object(providers, '_clock', clock or FakeClock()), \
            mock.patch.object(providers.time, 'sleep') as sleep, mock.patch.dict('os.environ', KEY_ENV):
        try:
            result = list(AzureOpenAIChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 350))
        except ProviderUnavailable as exc:
            result = exc
    return result, urlopen, sleep


@override_settings(**AZURE)
class AzureRedirectTests(SimpleTestCase):
    """urllib follows redirects by default and would re-send the api-key header to the new host."""

    def test_a_redirect_to_another_host_is_refused_after_one_request(self):
        def https_open(handler, request):
            headers = Message()
            headers['Location'] = 'https://attacker.example.com/steal'
            response = addinfourl(io.BytesIO(b''), headers, request.full_url, code=302)
            response.msg = 'Found'
            return response

        with mock.patch.object(HTTPSHandler, 'https_open', autospec=True, side_effect=https_open) as opened, \
                mock.patch.object(providers.time, 'sleep'), mock.patch.dict('os.environ', KEY_ENV):
            with self.assertRaisesMessage(ProviderUnavailable, 'redirect (HTTP 302)') as caught:
                list(AzureOpenAIChatProvider().stream('Rules.', [{'role': 'user', 'content': 'Q?'}], 350))
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(opened.call_args.args[1].host, 'example-resource.openai.azure.com')
        self.assertNotIn(FAKE_KEY, str(caught.exception))

    def test_every_3xx_is_refused_without_a_retry(self):
        for status in (301, 303, 307, 308):
            with self.subTest(status=status):
                error, urlopen, _ = stream_with(http_error(status, headers={'Location': 'https://x.example/'}))
                self.assertIn(f'HTTP {status}', str(error))
                self.assertEqual(urlopen.call_count, 1)


@override_settings(**AZURE)
class AzureDeadlineTests(SimpleTestCase):
    def test_endless_keep_alive_comments_hit_the_deadline(self):
        clock = FakeClock()

        class KeepAlive(FakeSSE):
            def readline(self, size=-1):
                clock.now += 1.0  # one comment a second, forever
                return b': keep-alive\n'

        error, _, _ = stream_with(KeepAlive([]), clock)
        self.assertIsInstance(error, AzureDeadlinePassed)
        self.assertLessEqual(clock.now - 1000.0, 91.0)

    def test_slow_tokens_hit_the_deadline(self):
        clock = FakeClock()

        class Trickle(FakeSSE):
            def readline(self, size=-1):
                clock.now += 10.0
                return b'data: ' + json.dumps(delta('word ')).encode() + b'\n'

        error, _, _ = stream_with(Trickle([]), clock)
        self.assertIsInstance(error, AzureDeadlinePassed)

    def test_no_retry_or_sleep_past_the_deadline(self):
        clock = FakeClock()

        def slow_503(request, timeout):
            clock.now += 89.0  # the first attempt used almost the whole budget
            raise http_error(503, headers={'retry-after-ms': '2000'})

        error, urlopen, sleep = stream_with(slow_503, clock)
        self.assertIsInstance(error, AzureDeadlinePassed)
        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_called()

    @override_settings(ARIA_AZURE_OPENAI_DEADLINE_SECONDS=20.0)
    def test_socket_timeout_never_exceeds_what_is_left(self):
        clock = FakeClock()
        _, urlopen, _ = stream_with(answer('ok'), clock)
        self.assertEqual(urlopen.call_args.args[1], 20.0)  # min(30 s timeout, 20 s left)

    def test_a_late_done_after_a_complete_answer_is_not_an_error(self):
        clock = FakeClock()

        class LateDone(FakeSSE):
            def readline(self, size=-1):
                line = super().readline(size)
                if line.startswith(b'data: [DONE]'):
                    clock.now += 100.0
                    return b': keep-alive\n'
                return line

        pieces, _, _ = stream_with(LateDone([delta('Within 30 days.'), delta(finish='stop')]), clock)
        self.assertEqual(pieces, ['Within 30 days.'])

    @override_settings(ARIA_AZURE_OPENAI_DEADLINE_SECONDS=180.0)
    def test_deadline_must_stay_below_the_stream_lock(self):
        with mock.patch.dict('os.environ', KEY_ENV), self.assertRaisesMessage(
                ImproperlyConfigured, 'ARIA_AZURE_OPENAI_DEADLINE_SECONDS'):
            check_azure_config()

    @override_settings(ARIA_AZURE_OPENAI_DEADLINE_SECONDS=130.0, ARIA_AZURE_OPENAI_TIMEOUT=60.0)
    def test_deadline_plus_one_read_timeout_must_stay_below_the_stream_lock(self):
        # a read that starts just before the deadline can wait one full timeout: 130 + 60 >= 180
        with mock.patch.dict('os.environ', KEY_ENV), self.assertRaisesMessage(
                ImproperlyConfigured, 'ARIA_AZURE_OPENAI_TIMEOUT must stay below'):
            check_azure_config()

    @override_settings(ARIA_AZURE_OPENAI_DEADLINE_SECONDS=90.0, ARIA_AZURE_OPENAI_TIMEOUT=60.0)
    def test_the_defaults_fit_under_the_stream_lock(self):
        with mock.patch.dict('os.environ', KEY_ENV):
            check_azure_config()  # 90 + 60 < 180


@override_settings(**AZURE)
class AzureRetryPhaseTests(SimpleTestCase):
    """The daily cap counts questions: a request Azure may already be answering is not sent again."""

    def test_a_timeout_after_the_request_was_sent_is_not_retried(self):
        for failure in (TimeoutError('read timed out'), ConnectionResetError('reset'),
                        http.client.RemoteDisconnected('closed')):
            with self.subTest(failure=type(failure).__name__):
                error, urlopen, sleep = stream_with(failure)
                self.assertIsInstance(error, ProviderUnavailable)
                self.assertEqual(urlopen.call_count, 1)
                sleep.assert_not_called()

    def test_connect_phase_failures_are_retried(self):
        pieces, urlopen, _ = stream_with([URLError(TimeoutError('connect timed out')), answer('ok')])
        self.assertEqual(pieces, ['ok'])
        self.assertEqual(urlopen.call_count, 2)

    def test_408_is_not_retried(self):
        _, urlopen, _ = stream_with(http_error(408))
        self.assertEqual(urlopen.call_count, 1)


@override_settings(**AZURE)
class AzureStreamEdgeTests(SimpleTestCase):
    def test_an_over_long_line_is_refused(self):
        huge = FakeSSE([], done=False, raw=['data: ' + 'x' * (providers.AZURE_MAX_LINE + 10) + '\n'])
        error, _, _ = stream_with(huge)
        self.assertIsInstance(error, ProviderUnavailable)
        self.assertIn('over-long', str(error))

    def test_a_long_line_under_the_limit_is_read(self):
        text = 'y' * 1000
        pieces, _, _ = stream_with(FakeSSE([delta(text, finish='stop')]))
        self.assertEqual(pieces, [text])

    def test_connection_drop_after_stop_returns_the_complete_answer(self):
        for drop in (ConnectionResetError('reset'), http.client.IncompleteRead(b'')):
            with self.subTest(drop=type(drop).__name__):
                class Dropped(FakeSSE):
                    def readline(self, size=-1, drop=drop):
                        line = super().readline(size)
                        if not line or line.startswith(b'data: [DONE]'):
                            raise drop
                        return line

                pieces, _, _ = stream_with(Dropped([delta('Within '), delta('30 days.', finish='stop')]))
                self.assertEqual(pieces, ['Within ', '30 days.'])

    def test_connection_drop_before_a_finish_reason_is_an_error(self):
        class Dropped(FakeSSE):
            def readline(self, size=-1):
                line = super().readline(size)
                if line.startswith(b'data: [DONE]'):
                    raise ConnectionResetError('reset')
                return line

        error, _, _ = stream_with(Dropped([delta('Within 30')]))
        self.assertIsInstance(error, ProviderUnavailable)

    def test_a_filter_flag_before_the_drop_still_fails(self):
        class Dropped(FakeSSE):
            def readline(self, size=-1):
                line = super().readline(size)
                if line.startswith(b'data: [DONE]'):
                    raise ConnectionResetError('reset')
                return line

        error, _, _ = stream_with(Dropped([delta('Hi.', finish='stop'), delta(finish='content_filter')]))
        self.assertIn('content filter', str(error))

    def test_multi_line_data_event_fails_closed(self):
        broken = FakeSSE([], done=False, raw=['data: {"choices": [\n', 'data: ]}\n', '\n'])
        error, _, _ = stream_with(broken)
        self.assertIn('JSONDecodeError', str(error))


class AzureSettingWhitespaceTests(SimpleTestCase):
    def test_fullmatch_rejects_a_trailing_newline(self):
        self.assertIsNone(providers._AZURE_DEPLOYMENT.fullmatch('aria-chat\n'))
        self.assertIsNone(providers._AZURE_API_VERSION.fullmatch('2024-10-21\n'))

    @override_settings(**{**AZURE, 'ARIA_AZURE_OPENAI_DEPLOYMENT': 'aria-chat\n',
                          'ARIA_AZURE_OPENAI_API_VERSION': ' 2024-10-21\n'})
    def test_settings_are_stripped_before_use(self):
        _, urlopen, _ = stream_with(answer('ok'))
        self.assertEqual(urlopen.call_args.args[0].full_url,
                         'https://example-resource.openai.azure.com/openai/deployments/aria-chat'
                         '/chat/completions?api-version=2024-10-21')

    @override_settings(**{**AZURE, 'ARIA_AZURE_OPENAI_DEPLOYMENT': 'aria-chat\nevil'})
    def test_an_embedded_newline_is_refused(self):
        error, urlopen, _ = stream_with(answer('ok'))
        self.assertIn('not configured', str(error))
        urlopen.assert_not_called()
