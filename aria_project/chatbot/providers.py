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
unknown provider name, Claude refusing) is raised as ProviderUnavailable, so callers handle a
single error type: 503 before streaming starts, an `error` SSE event once it has.

Settings: ARIA_LLM_PROVIDER (ollama | claude | off), ARIA_EMBED_PROVIDER (ollama | fastembed),
ARIA_CLAUDE_MODEL, ARIA_CLAUDE_TIMEOUT, ARIA_FASTEMBED_MODEL, ARIA_FASTEMBED_CACHE_DIR,
OLLAMA_BASE_URL, OLLAMA_CHAT_MODEL, OLLAMA_EMBED_MODEL. The Claude key is read from the
ANTHROPIC_API_KEY environment variable only (never from settings or the repo).

The `anthropic` and `fastembed` packages are imported lazily, so a missing optional dependency
only fails when that provider is selected. Providers are read-only text generators: no tools,
no function calling, no database access (invariant 5).
"""
import json
import os
import threading
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from django.conf import settings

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

CHAT_PROVIDERS = {'ollama': OllamaChatProvider, 'claude': ClaudeChatProvider}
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
