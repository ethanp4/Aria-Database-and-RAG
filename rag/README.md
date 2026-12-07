# Local RAG service

The Django app retrieves document chunks from PostgreSQL with pgvector and streams grounded answers from a chat model. Locally both the chat model and the embeddings come from Ollama; in production there is no model server (see [Providers](#providers)). The source documents are under `documents/`.

## Start the services

From the repository root, start PostgreSQL and Ollama:

```powershell
docker compose up db ollama -d
```

Pull the chat and embedding models into Ollama's persistent volume:

```powershell
docker compose exec ollama ollama pull qwen3:4b-instruct
docker compose exec ollama ollama pull all-minilm:l6-v2
```

Docker Desktop on Windows needs its WSL 2 backend and NVIDIA GPU passthrough enabled for Ollama to use the GPU. The current Ollama image also needs **NVIDIA driver 550 or newer**; with an older driver it logs `NVIDIA driver too old` and silently falls back to CPU (works, but the first answer can take over a minute). Check with `docker compose exec ollama ollama ps` while a response is generating: the `PROCESSOR` column should say `GPU`.

If port 5433 is already taken on your machine, set `DB_DOCKER_PORT` and `DB_PORT` in `.env` to a free port (e.g. 5434); the indexer and `runserver` read `DB_PORT`.

## Index the documents

Create or activate a Python environment, then install the indexer's dependencies:

```powershell
python -m pip install -r rag/requirements.txt
python rag/ingest_documents.py
```

The indexer uses the Ollama `all-minilm:l6-v2` model and writes 384-dimensional embeddings to `rag_document_chunks`. Re-run it after editing documents; it updates changed chunks and removes stale ones.

Without Ollama (for example when indexing the production database), embed in-process instead; `fastembed` downloads the same model (about 90 MB) on first use:

```powershell
$env:ARIA_EMBED_PROVIDER = "fastembed"
python rag/ingest_documents.py
```

## Start Django

```powershell
docker compose up --build django
```

## API

`POST /api/chat/stream/` accepts `{"message":"..."}` (max 1000 characters) and returns server-sent events:

1. `sources`: `{"sources": [{"title", "heading", "path"}, ...]}` (the citations)
2. `token`: `{"text": "..."}`, repeated as the model streams
3. `done` (`{"refused": true}` when no relevant source was found) or `error`

- Requires a logged-in session (401 otherwise). It is a session-authenticated POST, so the browser must send the `X-CSRFToken` header (value from the `csrftoken` cookie), or Django returns 403.
- Customer accounts retrieve `shared/` and `customer/` documents only. Staff and admin can also retrieve `support/` documents. Scoping is enforced server-side in `chatbot/views.py` (`allowed_source_prefixes`).
- **Refusal (invariant 6):** chunks with cosine similarity below `ARIA_RAG_MIN_SIMILARITY` (default 0.35) are discarded. If none remain, the endpoint refuses and points the user to the support team without calling the model. The 0.35 default was calibrated on `all-minilm:l6-v2`: in-scope questions scored ≥ 0.40, off-topic ones ≤ 0.32. Re-check it if you change the embedding model, chunking, or documents.
- The chatbot is read-only. It has no write access and cannot place, cancel, or refund orders.

## Providers

`aria_project/chatbot/providers.py` hides which service generates answers and embeddings. Pick them with settings (environment variables):

| Setting | Values | Default | Production |
|---|---|---|---|
| `ARIA_LLM_PROVIDER` | `ollama`, `claude` | `ollama` | `claude` |
| `ARIA_EMBED_PROVIDER` | `ollama`, `fastembed` | `ollama` | `fastembed` |
| `ARIA_CLAUDE_MODEL` | a Claude model id | `claude-haiku-5-5` | same |
| `ARIA_LLM_MAX_TOKENS` | integer | `1024` | same |
| `ARIA_CLAUDE_TIMEOUT` | seconds per attempt | `60` | same |
| `ARIA_FASTEMBED_MODEL` | fastembed model name | `sentence-transformers/all-MiniLM-L6-v2` | same |
| `ARIA_FASTEMBED_CACHE_DIR` | directory | fastembed's temp dir | a persistent path |
| `ANTHROPIC_API_KEY` | secret | empty | set in the host's secret store |

- **Claude (production chat):** streams with the official `anthropic` SDK. It uses the small, cheap Haiku model at `effort: low` with a bounded `max_tokens`. The stable instructions block of the system prompt is marked for prompt caching, and the per-question excerpts follow it. Current Claude models reject sampling parameters, so no `temperature` is sent; the prompt keeps answers grounded instead. The key is read from the `ANTHROPIC_API_KEY` environment variable only. Never put it in the repo; `.env` is git-ignored.
- **fastembed (production embeddings):** runs all-MiniLM-L6-v2 in-process on the CPU (ONNX). The model downloads on first use, so point `ARIA_FASTEMBED_CACHE_DIR` at a persistent directory and warm it once at deploy time.
- `anthropic` and `fastembed` are imported only when their provider is selected, so a missing package fails only that provider.

### Interface (for new callers)

```python
from chatbot.providers import ProviderUnavailable, get_chat_provider, get_embedder

vectors = get_embedder().embed(["text one", "text two"])        # list of 384-float lists
for text in get_chat_provider().stream(
    [STABLE_INSTRUCTIONS, per_request_context],                  # str or list; first block is cached
    [{"role": "user", "content": question}],                     # ends with a user turn
    max_tokens=1024,
):
    ...
```

Every failure (service down, timeout, bad response, missing package or key, unknown provider, Claude refusing) raises `ProviderUnavailable`. The chat endpoint turns it into a 503 before streaming starts, or an `error` event after. The request is sent on the first iteration, not when `stream()` is called. Providers only generate text: no tools and no database access (invariant 5). The refusal for no relevant source (invariant 6) happens before any provider is called.

### Embedding parity (Ollama vs fastembed)

Both providers run the same all-MiniLM-L6-v2 weights, truncate at the same 256-token limit, and return unit-length 384-dimensional vectors. Measured on 2026-12-06 (Ollama `all-minilm:l6-v2`, fastembed 0.9.1 `sentence-transformers/all-MiniLM-L6-v2`), as the cosine similarity between the two providers' vectors for the same text:

| Sample | Texts | Min | Mean |
|---|---|---|---|
| Questions (in scope and off topic) and policy sentences, plus the first 800 characters of 5 documents | 15 | 0.999998 | 0.999999 |
| Every chunk the indexer writes (title, heading, content; up to 174 words) | 25 | 0.999997 | 0.999998 |
| Whole documents (up to 499 words, so both truncate) | 10 | 0.999997 | 0.999998 |

Question-to-document similarity was 0.8292 with Ollama on both sides, 0.8292 with fastembed on both sides, and 0.8292 mixed.

So the providers are interchangeable. An index built with one can be searched with the other, and the 0.35 `ARIA_RAG_MIN_SIMILARITY` calibration still holds. **Changing the embedding *model*** (not the provider) does need a full re-index and a fresh threshold calibration. The search also rejects any vector that isn't 384-dimensional.

Tests: `python manage.py test chatbot` (providers are mocked, no network; the pgvector search tests run when the extension is available).
