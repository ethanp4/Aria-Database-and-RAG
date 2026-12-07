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

So the providers are interchangeable. An index built with one can be searched with the other, and the 0.35 `ARIA_RAG_MIN_SIMILARITY` calibration still holds. Both providers therefore share one canonical embedding-space id, `all-MiniLM-L6-v2`.

### Index and query must use the same embedding space (fail closed)

The indexer records which embedding space it wrote in the one-row table `rag_index_meta`, using the canonical id. It writes that row in the same transaction as the vectors. Before embedding a question, the chatbot compares that id with the active embedder's canonical id (`get_embedder().model_id`).

The chatbot does not search, and answers 503 (logged as `re-index required: ...`), in any of these cases:

- the table is missing
- the row is missing
- the recorded dimensions are not 384
- the ids differ

It never calls the embedder or the chat model in those cases.

The canonical ids are mapped in `CANONICAL_EMBED_MODELS` (`aria_project/chatbot/providers.py`) and `CANONICAL_EMBED_MODEL` (`rag/ingest_documents.py`); keep the two in step. A model name with no mapping is its own id, so switching to an unmapped model can never match an old index by accident.

**Re-indexing.** Run `python rag/ingest_documents.py`, with `ARIA_EMBED_PROVIDER` set to the provider you want. Re-index:

- after editing documents
- on any database whose index predates `rag_index_meta` (the chatbot answers 503 there until you do)
- after changing the embedding *model*

A model change also needs a fresh `ARIA_RAG_MIN_SIMILARITY` calibration and a new canonical-id mapping. The script re-embeds every chunk and updates `rag_index_meta` in one transaction.

### Index tables (DDL)

`rag/ingest_documents.py` creates these. A future Django migration must match them exactly:

```sql
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS rag_document_chunks (
  source_path TEXT NOT NULL,
  chunk_index INTEGER NOT NULL,
  title TEXT NOT NULL,
  heading TEXT NOT NULL,
  content TEXT NOT NULL,
  document_hash TEXT NOT NULL,
  embedding VECTOR(384) NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (source_path, chunk_index)
);

-- one row (id = 1): the embedding space every vector above belongs to
CREATE TABLE IF NOT EXISTS rag_index_meta (
  id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  embed_model TEXT NOT NULL,     -- canonical id, e.g. 'all-MiniLM-L6-v2'
  dimensions INTEGER NOT NULL,   -- 384
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

Tests: `python manage.py test chatbot` (providers are mocked, no network; the pgvector search tests run when the extension is available).
