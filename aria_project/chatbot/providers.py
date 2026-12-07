"""LLM and embedding providers for the RAG chatbot.

Production has no model server: answers come from the Claude API and question embeddings
are computed in-process with fastembed. Locally both default to the Ollama compose service.

Interface (everything a caller needs):

    get_chat_provider().stream(system, messages, max_tokens) -> iterator of text chunks
        system:     a string, or a list of strings. Put stable text first: with Claude the
                    first block is marked for prompt caching, so per-request text (retrieved
                    excerpts, tool results) belongs in later blocks or in `messages`.
        messages:   [{'role': 'user' | 'assistant', 'content': str}, ...], ending with 'user'.
        max_tokens: hard cap on the generated answer.
        The request starts on the first next(); nothing is sent before iteration.

    get_embedder().embed(texts) -> list[list[float]]
        One 384-dimensional all-MiniLM-L6-v2 vector per input text, in order.
    get_embedder().model_id -> canonical id of the embedding space (e.g. 'all-MiniLM-L6-v2').
        Callers searching an index must check it against the id the index was built with
        (rag_index_meta) and refuse on mismatch; see chatbot/views.py.

Every failure (provider down, timeout, bad response, missing optional dependency or API key,
unknown provider name, Claude refusing, Azure's content filter) is raised as ProviderUnavailable,
so callers handle a single error type: 503 before streaming starts, an `error` SSE event once it has.

Settings: ARIA_LLM_PROVIDER (ollama | claude | azure | off), ARIA_EMBED_PROVIDER (ollama | fastembed),
ARIA_CLAUDE_MODEL, ARIA_CLAUDE_TIMEOUT, ARIA_AZURE_OPENAI_ENDPOINT, ARIA_AZURE_OPENAI_DEPLOYMENT,
ARIA_AZURE_OPENAI_API_VERSION, ARIA_AZURE_OPENAI_MODEL, ARIA_AZURE_OPENAI_TIMEOUT,
ARIA_FASTEMBED_MODEL, ARIA_FASTEMBED_CACHE_DIR, OLLAMA_BASE_URL, OLLAMA_CHAT_MODEL,
OLLAMA_EMBED_MODEL. API keys are read from the environment only (never from settings or the
repo): ANTHROPIC_API_KEY for Claude, ARIA_AZURE_OPENAI_API_KEY for Azure OpenAI.

The `anthropic` and `fastembed` packages are imported lazily, so a missing optional dependency
only fails when that provider is selected; Ollama and Azure OpenAI use urllib only. Providers are
read-only text generators: no tools, no function calling, no database access (invariant 5).
"""
import http.client
import json
import os
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

EMBEDDING_DIMENSIONS = 384

# Provider-specific model names -> one canonical id for the embedding *space*. Ollama's
# all-minilm:l6-v2 and fastembed's copy return the same vectors (cosine >= 0.999997, measured
# in rag/README.md), so they share an id and an index built with one is searchable with the other.
# rag/ingest_documents.py writes the same ids into rag_index_meta; keep the two maps in step.
CANONICAL_EMBED_MODELS = {
    'all-minilm:l6-v2': 'all-MiniLM-L6-v2',
    'sentence-transformers/all-MiniLM-L6-v2': 'all-MiniLM-L6-v2',
}


def canonical_embed_model(name):
    """Canonical embedding-space id; unknown names map to themselves (so they never match by accident)."""
    return CANONICAL_EMBED_MODELS.get(name, name)


class ProviderUnavailable(Exception):
    """The configured chat or embedding provider could not produce a result."""


def _system_blocks(system):
    blocks = [system] if isinstance(system, str) else list(system)
    return [block for block in blocks if block]


# --- Ollama (local default) -------------------------------------------------------------

def _open_ollama(request, timeout):
    """urlopen() for the configured Ollama server only.

    OLLAMA_BASE_URL comes from settings, never from the user; still, refuse anything but
    http(s) so a misconfigured value can't make urlopen read file:// or custom schemes.
    """
    if urlsplit(request.full_url).scheme not in ('http', 'https'):
        raise ProviderUnavailable('OLLAMA_BASE_URL must be an http(s) URL')
    # scheme checked above, so bandit's B310 (file:/custom schemes) doesn't apply
    return urlopen(request, timeout=timeout)  # nosec B310


def _ollama_request(endpoint, payload):
    return Request(
        f'{settings.OLLAMA_BASE_URL}{endpoint}',
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )


# appended when the model hit the max_tokens cap mid-answer, so a cut-off answer never reads as complete
TRUNCATION_NOTE = '\n\n(Answer cut short — ask a narrower question or contact support.)'
OLLAMA_KEEP_ALIVE = '30m'
OLLAMA_NUM_CTX = 2048


class OllamaChatProvider:
    name = 'ollama'

    def stream(self, system, messages, max_tokens):
        request = _ollama_request('/api/chat', {
            'model': settings.OLLAMA_CHAT_MODEL,
            'messages': [{'role': 'system', 'content': '\n\n'.join(_system_blocks(system))}, *messages],
            'stream': True,
            'think': False,
            # keep the model loaded between questions (a cold load costs many seconds on a laptop
            # CPU); the trimmed prompt (chatbot/views.py) fits a small context, which is faster
            'keep_alive': OLLAMA_KEEP_ALIVE,
            'options': {'temperature': 0.2, 'num_ctx': OLLAMA_NUM_CTX, 'num_predict': max_tokens},
        })
        try:
            with _open_ollama(request, 180) as response:
                for line in response:
                    if not line.strip():
                        continue
                    chunk = json.loads(line.decode('utf-8'))
                    text = chunk.get('message', {}).get('content', '')
                    if text:
                        yield text
                    if chunk.get('error'):
                        raise ProviderUnavailable('Ollama reported an error mid-stream')
                    if chunk.get('done'):
                        if chunk.get('done_reason') == 'length':
                            yield TRUNCATION_NOTE
                        return
        # URLError/HTTPError/timeouts are OSErrors; JSONDecodeError is a ValueError
        except (OSError, ValueError) as exc:
            raise ProviderUnavailable(f'Ollama chat failed: {type(exc).__name__}') from exc


class OllamaEmbedder:
    name = 'ollama'

    @property
    def model_id(self):
        return canonical_embed_model(settings.OLLAMA_EMBED_MODEL)

    def embed(self, texts):
        request = _ollama_request('/api/embed', {
            'model': settings.OLLAMA_EMBED_MODEL,
            'input': list(texts),
            'truncate': True,
        })
        try:
            with _open_ollama(request, 60) as response:
                embeddings = json.loads(response.read().decode('utf-8'))['embeddings']
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ProviderUnavailable(f'Ollama embed failed: {type(exc).__name__}') from exc
        return _checked(embeddings, len(texts))


# --- Claude API (production chat) -------------------------------------------------------


class ClaudeChatProvider:
    name = 'claude'

    def stream(self, system, messages, max_tokens):
        api_key = os.environ.get('ANTHROPIC_API_KEY', '').strip()
        if not api_key:
            raise ProviderUnavailable('ANTHROPIC_API_KEY is not set')
        try:
            import anthropic
        except ImportError as exc:
            raise ProviderUnavailable('the anthropic package is not installed') from exc

        blocks = [{'type': 'text', 'text': text} for text in _system_blocks(system)]
        if blocks:
            # cache the stable leading block (instructions); later blocks vary per request
            blocks[0]['cache_control'] = {'type': 'ephemeral'}

        client = anthropic.Anthropic(api_key=api_key, timeout=settings.ARIA_CLAUDE_TIMEOUT, max_retries=2)
        try:
            with client.messages.stream(
                model=settings.ARIA_CLAUDE_MODEL,
                max_tokens=max_tokens,
                system=blocks,
                messages=list(messages),
                # Short grounded answers: lowest effort, so the model thinks little or not at
                # all (thinking is left at the model default; `disabled` is rejected by some
                # current models, so a model override can't break the request). Sampling
                # parameters (temperature) are rejected by current Claude models: none are sent.
                output_config={'effort': 'low'},
            ) as stream:
                yield from stream.text_stream
                final = stream.get_final_message()
        except anthropic.APIError as exc:
            raise ProviderUnavailable(f'Claude request failed: {type(exc).__name__}') from exc
        if final.stop_reason == 'refusal':
            raise ProviderUnavailable('Claude declined the request')
        if final.stop_reason == 'max_tokens':
            yield TRUNCATION_NOTE


# --- Azure OpenAI (chat completions over HTTPS, urllib only) ----------------------------
#
# POST {endpoint}/openai/deployments/{deployment}/chat/completions?api-version=<version>, header
# `api-key`, body {"stream": true, ...}; the answer comes back as server-sent events, one
# `data: {json}` line per chunk (choices[0].delta.content), ending with `data: [DONE]`.
#
# api-version: 2024-10-21. Microsoft Learn's "Azure OpenAI image and audio REST API reference
# (2024-10-21)" (https://learn.microsoft.com/azure/foundry/openai/reference, page dated
# 2026-05-19, checked 2026-12-07) calls it "the GA release of the Azure OpenAI data plane
# inference specification". The same page's API-specs table lists the data plane as `v1` (GA) /
# `v1 preview`, the newer API that drops api-version; this provider uses the dated path.
# Override with ARIA_AZURE_OPENAI_API_VERSION.
#
# Token cap: `max_tokens`. The v1 reference (learn.microsoft.com/rest/api/microsoft-foundry/
# azureopenai/chat, checked 2026-12-07) marks it deprecated in favour of `max_completion_tokens`
# but still accepted, and incompatible only with reasoning (o-series) models; gpt-4.1-mini is
# not a reasoning model, and `max_tokens` is the field the 2024-10-21 GA release documents.
# A reasoning-model deployment would need max_completion_tokens and no temperature: not supported.

AZURE_HOST_SUFFIXES = ('.openai.azure.com', '.cognitiveservices.azure.com')
AZURE_KEY_ENV = 'ARIA_AZURE_OPENAI_API_KEY'
AZURE_TEMPERATURE = 0.2          # grounded, repeatable answers
AZURE_MAX_ATTEMPTS = 3           # like the Claude client's max_retries=2
AZURE_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
AZURE_MAX_RETRY_WAIT = 4.0       # seconds; a longer Retry-After gives up instead of holding the worker
AZURE_MAX_LINE = 65536           # bytes per SSE line; a longer one is refused, not buffered
_AZURE_RESOURCE = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?')
_AZURE_DEPLOYMENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
_AZURE_API_VERSION = re.compile(r'\d{4}-\d{2}-\d{2}(?:-preview)?')
_AZURE_ERROR_CODE = re.compile(r'[A-Za-z_]{1,40}')


class _RefuseRedirects(HTTPRedirectHandler):
    """Never follow a redirect: urllib would re-send the `api-key` header to the Location host,
    past the endpoint allow-list. Returning None makes urllib raise HTTPError with the 3xx code."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# the only way Azure requests are sent (tests patch _azure_urlopen)
_AZURE_OPENER = build_opener(_RefuseRedirects)


def _azure_urlopen(request, timeout):
    # the URL was built from azure_endpoint(): https on an Azure OpenAI host (bandit B310)
    return _AZURE_OPENER.open(request, timeout=timeout)  # nosec B310


def _clock():
    return time.monotonic()


def _azure_deployment():
    return (settings.ARIA_AZURE_OPENAI_DEPLOYMENT or '').strip()


def _azure_api_version():
    return (settings.ARIA_AZURE_OPENAI_API_VERSION or '').strip()


def azure_endpoint(value):
    """'https://<resource>.openai.azure.com' (or .cognitiveservices.azure.com), else ValueError.

    Only Azure OpenAI hosts, over https, with nothing but the host: the request carries the API
    key, so a mistyped or hostile setting must never send it (or the prompt) anywhere else."""
    try:
        parts = urlsplit((value or '').strip())
        port = parts.port
    except ValueError:
        raise ValueError('ARIA_AZURE_OPENAI_ENDPOINT is not a valid URL') from None
    if parts.scheme != 'https':
        raise ValueError('ARIA_AZURE_OPENAI_ENDPOINT must be an https:// URL')
    if parts.username or parts.password or port not in (None, 443) or parts.query or parts.fragment \
            or parts.path not in ('', '/'):
        raise ValueError('ARIA_AZURE_OPENAI_ENDPOINT must be just https://<resource>.openai.azure.com/')
    host = parts.hostname or ''
    for suffix in AZURE_HOST_SUFFIXES:
        if host.endswith(suffix) and _AZURE_RESOURCE.fullmatch(host[:-len(suffix)]):
            return f'https://{host}'
    raise ValueError('ARIA_AZURE_OPENAI_ENDPOINT must be on *.openai.azure.com or *.cognitiveservices.azure.com')


def _azure_config_errors():
    """What is wrong with the Azure OpenAI settings (never including the key itself)."""
    errors = []
    try:
        azure_endpoint(settings.ARIA_AZURE_OPENAI_ENDPOINT)
    except ValueError as exc:
        errors.append(str(exc))
    if not _AZURE_DEPLOYMENT.fullmatch(_azure_deployment()):
        errors.append('ARIA_AZURE_OPENAI_DEPLOYMENT must be a deployment name (letters, digits, . _ -)')
    if not _AZURE_API_VERSION.fullmatch(_azure_api_version()):
        errors.append('ARIA_AZURE_OPENAI_API_VERSION must look like 2024-10-21')
    deadline, timeout = settings.ARIA_AZURE_OPENAI_DEADLINE_SECONDS, settings.ARIA_AZURE_OPENAI_TIMEOUT
    if not 0 < deadline < settings.ARIA_CHAT_STREAM_LOCK_SECONDS:
        errors.append('ARIA_AZURE_OPENAI_DEADLINE_SECONDS must be above 0 and below '
                      'ARIA_CHAT_STREAM_LOCK_SECONDS (the one-stream-per-account lock)')
    # the socket timeout is set once, when the request opens: a read that starts just before the
    # deadline can still wait one full timeout, so the worst case is deadline + timeout
    elif not 0 < timeout or deadline + timeout >= settings.ARIA_CHAT_STREAM_LOCK_SECONDS:
        errors.append('ARIA_AZURE_OPENAI_DEADLINE_SECONDS + ARIA_AZURE_OPENAI_TIMEOUT must stay below '
                      'ARIA_CHAT_STREAM_LOCK_SECONDS (a read can wait one timeout past the deadline)')
    if not os.environ.get(AZURE_KEY_ENV, '').strip():
        errors.append(f'{AZURE_KEY_ENV} is not set')
    return errors


def check_azure_config():
    """Refuse to start with ARIA_LLM_PROVIDER=azure and an incomplete or unsafe configuration.

    Called from ChatbotConfig.ready() (like payments' FakeGateway guard), so manage.py, runserver
    and gunicorn stop before serving instead of failing every answer."""
    if settings.ARIA_LLM_PROVIDER != 'azure':
        return
    errors = _azure_config_errors()
    if errors:
        raise ImproperlyConfigured('ARIA_LLM_PROVIDER=azure: ' + '; '.join(errors) + ' (docs/deploy.md)')


def _azure_retry_delay(headers, attempt):
    """Seconds to wait before the next attempt: the server's retry-after(-ms) hint or a backoff."""
    for name, scale in (('retry-after-ms', 0.001), ('retry-after', 1.0)):
        value = headers.get(name) if headers is not None else None
        if value is not None:
            try:
                return max(0.0, float(value) * scale)
            except ValueError:
                pass
    return 0.5 * (2 ** (attempt - 1))


def _azure_error_code(error):
    """The `error.code` of an Azure error body (e.g. content_filter), if it is a plain word."""
    try:
        body = json.loads(error.read(4096).decode('utf-8'))
        code = body['error']['code']
    except Exception:  # no body, not JSON, other shape: the status code alone is enough
        return ''
    return f' ({code})' if isinstance(code, str) and _AZURE_ERROR_CODE.fullmatch(code) else ''


class AzureDeadlinePassed(ProviderUnavailable):
    """ARIA_AZURE_OPENAI_DEADLINE_SECONDS ran out (a ProviderUnavailable like any other failure)."""

    def __init__(self):
        super().__init__('Azure OpenAI deadline passed (ARIA_AZURE_OPENAI_DEADLINE_SECONDS)')


def _remaining(deadline):
    left = deadline - _clock()
    if left <= 0:
        raise AzureDeadlinePassed()
    return left


def _open_azure(request, timeout, deadline):
    """Open the request, with up to AZURE_MAX_ATTEMPTS tries, all before `deadline` (a _clock()
    value). Every failure becomes ProviderUnavailable naming the status or the error type only:
    the request carries the API key, so no message ever includes the request or its headers.

    Retried: 429 and 5xx (Azure answered without generating), and URLError, which urllib raises
    while connecting and sending the request. Not retried: an OSError (read timeout, reset) while
    waiting for the response, because the request was sent and the model may already be generating
    a billed answer; and any 3xx (redirects are refused, see _RefuseRedirects)."""
    for attempt in range(1, AZURE_MAX_ATTEMPTS + 1):
        try:
            # each socket operation may wait at most until the deadline
            return _azure_urlopen(request, min(timeout, _remaining(deadline)))
        except HTTPError as exc:
            status, code = exc.code, _azure_error_code(exc)
            delay = _azure_retry_delay(exc.headers, attempt)
            exc.close()
            if 300 <= status < 400:
                raise ProviderUnavailable(f'Azure OpenAI answered with a redirect (HTTP {status}); '
                                          f'not followed') from None
            if status not in AZURE_RETRY_STATUSES or attempt == AZURE_MAX_ATTEMPTS or delay > AZURE_MAX_RETRY_WAIT:
                raise ProviderUnavailable(f'Azure OpenAI request failed: HTTP {status}{code}') from None
        except URLError as exc:  # connect/send phase: DNS, refused, TLS, connect timeout
            if attempt == AZURE_MAX_ATTEMPTS:
                raise ProviderUnavailable(f'Azure OpenAI request failed: {type(exc).__name__}') from None
            delay = _azure_retry_delay(None, attempt)
        except (OSError, http.client.HTTPException) as exc:  # after the request was sent
            raise ProviderUnavailable(f'Azure OpenAI request failed: {type(exc).__name__}') from None
        if delay >= _remaining(deadline):
            raise AzureDeadlinePassed()
        time.sleep(delay)
    raise ProviderUnavailable('Azure OpenAI request failed')  # not reached


def _content_filtered(choice):
    results = choice.get('content_filter_results')
    return isinstance(results, dict) and any(
        isinstance(result, dict) and result.get('filtered') for result in results.values())


class AzureOpenAIChatProvider:
    name = 'azure'

    def stream(self, system, messages, max_tokens):
        # wall clock for the whole answer: retries, waits and every line read (a stream of
        # keep-alive comments or a slow trickle of tokens must not hold the thread and the lock)
        deadline = _clock() + settings.ARIA_AZURE_OPENAI_DEADLINE_SECONDS
        if errors := _azure_config_errors():
            raise ProviderUnavailable('Azure OpenAI is not configured: ' + '; '.join(errors))
        url = (f'{azure_endpoint(settings.ARIA_AZURE_OPENAI_ENDPOINT)}/openai/deployments/'
               f'{quote(_azure_deployment(), safe="")}/chat/completions'
               f'?api-version={quote(_azure_api_version(), safe="")}')
        system_text = '\n\n'.join(_system_blocks(system))
        request = Request(url, method='POST', data=json.dumps({
            'messages': [*([{'role': 'system', 'content': system_text}] if system_text else []), *messages],
            'stream': True,
            'max_tokens': max_tokens,
            'temperature': AZURE_TEMPERATURE,
            # no tools / functions: the model can only write text (invariant 5)
        }).encode('utf-8'), headers={
            'Content-Type': 'application/json',
            'Accept': 'text/event-stream',
            'api-key': os.environ[AZURE_KEY_ENV].strip(),
        })
        with _open_azure(request, settings.ARIA_AZURE_OPENAI_TIMEOUT, deadline) as response:
            yield from _azure_events(response, deadline)


def _azure_lines(response, deadline):
    """The stream's lines, each at most AZURE_MAX_LINE bytes, checking the deadline before every
    read (comments and blank lines included)."""
    while True:
        _remaining(deadline)
        raw = response.readline(AZURE_MAX_LINE + 1)
        if not raw:
            return
        if len(raw) > AZURE_MAX_LINE:
            raise ProviderUnavailable('Azure OpenAI sent an over-long stream line')
        yield raw


def _azure_events(response, deadline):
    """Text chunks from Azure's SSE stream. Ends cleanly only on a finish_reason or [DONE]: a cut
    connection must not pass for a complete answer, and a content-filter stop is an error, so
    the visitor gets the standard failure message instead of a half answer (the page replaces
    any text already shown when the error event arrives; Ask Aria wording discards it).

    Once a `stop`/`length` finish_reason has arrived the answer is complete: a connection that
    drops (or the deadline passing) before [DONE] then ends the stream normally. Filter flags are
    checked on every chunk as it arrives, so one seen before the drop has already raised."""
    finished = False
    try:
        for raw in _azure_lines(response, deadline):
            line = raw.decode('utf-8').strip()
            if not line.startswith('data:'):
                continue  # blank separators, `: keep-alive` comments, event:/id: lines
            # Azure sends each chunk as one `data:` line, never a multi-line data event; one would
            # fail closed below (its first line alone is not valid JSON: JSONDecodeError)
            data = line[len('data:'):].strip()
            if data == '[DONE]':
                break
            chunk = json.loads(data)
            if not isinstance(chunk, dict):
                raise ValueError('chunk is not an object')
            if chunk.get('error'):
                raise ProviderUnavailable('Azure OpenAI reported an error mid-stream')
            # the first chunk can carry only prompt_filter_results, with no choices
            for choice in chunk.get('choices') or []:
                if not isinstance(choice, dict) or choice.get('index', 0) != 0:
                    continue
                reason = choice.get('finish_reason')
                if reason == 'content_filter' or _content_filtered(choice):
                    raise ProviderUnavailable('Azure OpenAI content filter stopped the answer')
                text = (choice.get('delta') or {}).get('content')
                if isinstance(text, str) and text:
                    yield text
                if reason == 'length':
                    finished = True
                    yield TRUNCATION_NOTE
                elif reason == 'stop':
                    finished = True
                elif reason is not None:  # tool_calls / function_call: never requested
                    raise ProviderUnavailable(f'Azure OpenAI stopped unexpectedly: {reason}'[:80])
    except AzureDeadlinePassed:
        if finished:
            return  # the complete answer arrived; only [DONE] was late
        raise
    # read timeouts and dropped connections are OSErrors (or http.client's IncompleteRead)
    except (OSError, http.client.HTTPException) as exc:
        if finished:
            return  # the complete answer arrived; the connection dropped before [DONE]
        raise ProviderUnavailable(f'Azure OpenAI stream failed: {type(exc).__name__}') from None
    # bad JSON or shapes: fail closed even after a finish_reason
    except (ValueError, AttributeError, TypeError) as exc:
        raise ProviderUnavailable(f'Azure OpenAI stream failed: {type(exc).__name__}') from None
    if not finished:
        raise ProviderUnavailable('Azure OpenAI stream ended before the answer was complete')


# --- fastembed (production embeddings, in-process, CPU) ---------------------------------

_fastembed_model = None
_fastembed_lock = threading.Lock()


def _load_fastembed():
    global _fastembed_model
    with _fastembed_lock:
        if _fastembed_model is None:
            try:
                from fastembed import TextEmbedding
            except ImportError as exc:
                raise ProviderUnavailable('the fastembed package is not installed') from exc
            try:
                _fastembed_model = TextEmbedding(
                    model_name=settings.ARIA_FASTEMBED_MODEL,
                    cache_dir=settings.ARIA_FASTEMBED_CACHE_DIR or None,
                )
            except Exception as exc:  # download or ONNX load failure: fail closed
                raise ProviderUnavailable(f'fastembed model load failed: {type(exc).__name__}') from exc
        return _fastembed_model


class FastEmbedEmbedder:
    name = 'fastembed'

    @property
    def model_id(self):
        return canonical_embed_model(settings.ARIA_FASTEMBED_MODEL)

    def embed(self, texts):
        model = _load_fastembed()
        try:
            embeddings = [[float(x) for x in vector] for vector in model.embed(list(texts))]
        except Exception as exc:
            raise ProviderUnavailable(f'fastembed failed: {type(exc).__name__}') from exc
        return _checked(embeddings, len(texts))


def _checked(embeddings, expected_count):
    if not isinstance(embeddings, list) or len(embeddings) != expected_count:
        raise ProviderUnavailable('the embedder returned the wrong number of vectors')
    if any(not isinstance(vector, list) or len(vector) != EMBEDDING_DIMENSIONS for vector in embeddings):
        raise ProviderUnavailable('the embedder returned an unexpected vector size')
    return embeddings


# --- selection --------------------------------------------------------------------------

CHAT_PROVIDERS = {'ollama': OllamaChatProvider, 'claude': ClaudeChatProvider, 'azure': AzureOpenAIChatProvider}
EMBEDDERS = {'ollama': OllamaEmbedder, 'fastembed': FastEmbedEmbedder}


def get_chat_provider():
    if settings.ARIA_LLM_PROVIDER == 'off':
        # callers check chatbot.budget.mode() first and never get here; this is the backstop
        raise ProviderUnavailable('ARIA_LLM_PROVIDER is off')
    provider = CHAT_PROVIDERS.get(settings.ARIA_LLM_PROVIDER)
    if provider is None:
        raise ProviderUnavailable(f'unknown ARIA_LLM_PROVIDER {settings.ARIA_LLM_PROVIDER!r}')
    return provider()


def get_embedder():
    embedder = EMBEDDERS.get(settings.ARIA_EMBED_PROVIDER)
    if embedder is None:
        raise ProviderUnavailable(f'unknown ARIA_EMBED_PROVIDER {settings.ARIA_EMBED_PROVIDER!r}')
    return embedder()
