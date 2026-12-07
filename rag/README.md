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

The indexer uses the Ollama `all-minilm:l6-v2` model and writes 384-dimensional embeddings to `rag_document_chunks`. Re-run it after editing documents; it updates changed chunks and removes stale ones. On an index built before hybrid search, the first run adds the `search_vector` column and its GIN index (see [Index tables](#index-tables-ddl)). After adding or rewording documents, run `manage.py rag_eval` (see [Evaluation](#evaluation)).

Documents live in `documents/shared/` (everyone), `documents/customer/` (customers) and `documents/support/` (staff and admin only). They must describe what the app really does; check `orders/pricing.py` (shipping and tax), `refunds/services.py` (return window, refund amounts, restocking) and the views before changing a policy statement.

Without Ollama (for example when indexing the production database), embed in-process instead; `fastembed` downloads the same model (about 90 MB) on first use:

```powershell
$env:ARIA_EMBED_PROVIDER = "fastembed"
python rag/ingest_documents.py
```

The indexer reads `DATABASE_URL` when it is set (otherwise `DB_*`; `DB_PASSWORD` is required, there is no default). A `DATABASE_URL` for any host but localhost always connects with TLS (`sslmode=require`, or the URL's `verify-ca` / `verify-full`). It reads only files that really live under `rag/documents`: a link pointing elsewhere stops the run. Against Neon use the **direct** host, not `-pooler`. The production image ships the indexer and documents at `/rag`, so the release step can run `python /rag/ingest_documents.py` (see `docs/deploy.md`).

## Start Django

```powershell
docker compose up --build django
```

## API

`POST /api/chat/stream/` accepts `{"message":"..."}` (max 1000 characters) and returns server-sent events:

1. `sources`: `{"sources": [{"title", "heading", "path"}, ...]}` (the citations, one item per document with its headings joined by ` · `: exactly the sources the model was given; an order-records source has `"path": "orders"`)
2. `token`: `{"text": "..."}`, repeated as the model streams
3. `suggestions` (refusals only, optional): `{"suggestions": [{"title", "question"}, ...]}`, up to 3 "Did you mean" document titles; the UI re-asks `question` when one is clicked. Never sent when the question is answered, including when order records answer it
4. `done` (`{"refused": true}` when no relevant source was found) or `error`

**No-model mode** (`ARIA_LLM_PROVIDER=off`, or the site-wide daily cap `ARIA_LLM_DAILY_CALLS` is used up; `chatbot/budget.py`): an answerable question gets `sources` (the same citations), one `token` with the note ("AI answers are paused for today — here are the policy sections." or "AI answers are switched off on this site — here are the policy sections."), `excerpts` `{"excerpts": [{"title", "heading", "path", "text"}, ...]}` (the trimmed excerpts the model would have been given; an order-records excerpt comes first when the question brought one), then `done` `{"paused": true}`. The model is never called and no consent is asked. Refusals are unchanged: no relevant source still refuses.

- Every response carries `X-Aria-Account`: `guest` or `<account id>|<role>|<url-encoded username>`, who the session is signed in as now (`assistant:ask` sends it too). The Ask Aria page compares it with the identity it was rendered for and stops sending, with a reload notice, when another tab signed in as someone else.
- **What the model sees:** the best 3 sources that passed the gate (`MAX_PROMPT_SOURCES` in `chatbot/views.py`), each excerpt cut to about 700 characters at a sentence end. Retrieval, scoring and the refusal decision are unchanged; this only shortens the prompt (speed).
- Requires a logged-in session (401 otherwise). It is a session-authenticated POST, so the browser must send the `X-CSRFToken` header (value from the `csrftoken` cookie), or Django returns 403.
- Customer accounts retrieve `shared/` and `customer/` documents only. Staff and admin can also retrieve `support/` documents. Scoping is enforced server-side in `chatbot/retrieval.py` (`allowed_source_prefixes`), in every search branch.
- **Refusal (invariant 6):** chunks whose hybrid score (see [Retrieval](#retrieval)) is below `ARIA_RAG_MIN_SIMILARITY` (default 0.41) are discarded. If none remain and the question brings no order records, the endpoint refuses and points the user to the support team without calling the model. It may add up to 3 "Did you mean" titles of documents scoring at least `ARIA_RAG_SUGGEST_FLOOR` (default 0.30): titles only, never their text. Re-check both with `manage.py rag_eval` after changing the embedding model, chunking, retrieval, or documents.
- The chatbot is read-only. It has no write access and cannot place, cancel, or refund orders.
- **Order records** (`chatbot/order_records.py`): a signed-in customer whose question is about their own order(s) ("where is my order?", "status of AR-000123") gets a read-only summary of their own orders in the prompt: the 5 most recent, or the AR references they named, filtered by `account`. A reference that isn't theirs reads exactly like one that doesn't exist. Staff and admin get the orders whose AR references they name (up to 3), and nothing without one. Fields: AR reference, status, dates, item names and quantities, totals, refund status. Never card or payment data, risk scores, product cost, addresses or contact details. The block is wrapped in `<order_records>` tags; the instructions say it is data, not instructions. When no policy chunk passes the threshold, order records alone answer only a narrow order-status question (an AR reference, "where is my…", "status", "track", "when will my … arrive", "what did I order", "has my … shipped", "show my orders") with no off-topic words (words that are neither order-status words, stop words, nor in the documents, e.g. "capital", "bitcoin"); anything else is refused with suggestions, without calling the model. A customer with no orders asking such a question gets a fixed message (no orders found, use Find my order, or contact support), also without the model.

## Retrieval

`chatbot/retrieval.py` (normalisation in `chatbot/query.py`):

1. **Normalise the question:** lowercase; replace slang and phrasing (`send back` → return, `money back` → refund, `wetty` → wetsuit, `reg` → regulator, `flippers` → fins, …); correct misspellings against a vocabulary built from the indexed documents the role may read plus a list of common English words (edit distance 1 for words up to 6 letters, 2 for longer; common English words, stop words and inflections of document words are left alone, so off-topic questions keep their own words). Ties go to a word that completes a known phrase with the words before it, then to a non-stop word ("mony" -> money, not many). Three-letter words are corrected only when they complete a phrase ("mony bak" -> money back -> refund), since most short words are one edit from another real word. The vocabulary is cached per `rag_index_meta.updated_at`.
2. **Candidates:** the 20 nearest chunks by pgvector cosine for the question as typed and, when it differs, as normalised (the higher cosine counts), plus the 20 best full-text matches (`search_vector @@` any search term, GIN index). All three branches are limited to the role's folders.
3. **Score:** `cosine + 0.3 × lexical`. `lexical` (0–1) is the IDF-weighted share of the question's search terms that the chunk matches in Postgres full-text (stemmed, so "diving" matches "dive"); a match in the title or heading counts 1.5×. IDF is counted in SQL on the same stemmed matches inside the role's folders: one pass over the scoped chunks per term (fine for a few hundred chunks; the GIN index serves only the full-text candidate branch). Revisit with a cached `ts_stat` table if the corpus grows to many thousands of chunks. Plain `ts_rank` was tried first: it has no IDF, so common words ("equipment") outranked the decisive one ("warranty").
4. **Re-rank and gate:** sort by score, keep at most 2 chunks per document and `ARIA_RAG_TOP_K` (5) in total, and drop everything below `ARIA_RAG_MIN_SIMILARITY`.

The lexical part adds at most 0.3, so a keyword match alone (cosine near 0) can never pass the 0.41 threshold; it can only become a suggestion.

## Evaluation

`rag/eval/questions.yaml` holds 74 fixed questions: exact (18), paraphrased (14), misspelled or slang (15), vague (6), out of scope that must refuse (12), and role-scoped (9: staff questions answered from `support/`, and the same questions from a customer, which must never retrieve `support/`). `rag/eval/holdout.yaml` holds 16 more, written after tuning and never used to tune.

```bash
# repo root, Git Bash; needs the indexed database and Ollama (or ARIA_EMBED_PROVIDER=fastembed)
MSYS_NO_PATHCONV=1 docker compose run --rm --no-deps -v "$(pwd -W)/aria_project:/app" -v "$(pwd -W)/rag:/rag:ro" django python manage.py rag_eval [--verbose] [--sweep] [--category vague] [--questions /rag/eval/holdout.yaml] [--with-model]
```

It prints hit@3 (an expected document among the first 3 distinct documents of the sources; a refusal is a miss), refusal accuracy on the must-refuse questions, false refusals, decision accuracy, scope leaks, and whether every "Did you mean" question (`Tell me about <title>`) answers from its own document. `--sweep` repeats the metrics for thresholds 0.25–0.55. Without `--with-model` no chat model is called; with it, each answered question is sent to the configured chat model and the command reports how many answers cite a retrieved source title.

### Before and after (2026-12-06, `all-minilm:l6-v2`, 70 questions)

| Run | Documents | Retrieval | Threshold | hit@3 | Must-refuse refused | False refusals | Decisions correct |
|---|---|---|---|---|---|---|---|
| Before | 10 | cosine only | 0.35 | 14/55 (25.5%) | 12/12 (100%) | 25/55 (45.5%) | 42/67 (62.7%) |
| New documents only | 32 | cosine only | 0.35 | 44/55 (80.0%) | 12/12 (100%) | 6/55 (10.9%) | 61/67 (91.0%) |
| After | 32 | hybrid + normalisation | 0.41 | 55/55 (100%) | 12/12 (100%) | 0/55 (0%) | 67/67 (100%) |
| After, held-out set (16) | 32 | hybrid + normalisation | 0.41 | 10/11 (90.9%) | 5/5 (100%) | 1/11 | 15/16 (93.8%) |
| Short-word spelling fix (74: +4 misspelled) | 32 | hybrid + normalisation | 0.41 | 59/59 (100%) | 12/12 (100%) | 0/59 (0%) | 71/71 (100%) |

Before, with the old 10 documents, only 19 of the 55 answerable questions had their document indexed; hit@3 on those 19 was 14/19 (73.7%). Misspelled questions went from 2/11 (before) and 6/11 (new documents, cosine only) to 11/11. The short-word spelling fix (2026-12-06, after the end-to-end test refused "how do i get my mony bak") left the original 70 questions and the held-out set unchanged (55/55, 12/12, 67/67; held-out 15/16) and added four misspelled questions (typo-12 to typo-15), all hits. "i want my mony bak for these fins" was tried and not added: it normalises correctly but the fit guide outranks the returns documents.

Threshold calibration (after): in-scope questions' best score was ≥ 0.435, out-of-scope ≤ 0.377 ("Can you recommend a stock to buy?" matches the product catalogue guide's "stock"). 0.41 sits in the middle of that gap; at 0.35 that question passes. The suggestion floor 0.30 sits below the threshold by about the width of that gap, so near-misses get "Did you mean" titles while 10 of the 12 off-topic questions (best ≤ 0.27) get none; the weather question (0.31) is offered the wetsuit thickness guide and the stock question (0.377) the catalogue guide, titles only. All 32 "Did you mean" questions answer from their own document. The held-out miss was "Can I talk to a human?" (best 0.24): it is refused, and the refusal itself offers a person.

**With the chat model** (`--with-model --category exact`, Ollama `qwen3:4b-instruct` on CPU, same 18 retrieved source sets): answers citing a retrieved source title went from 13/18 with the previous instructions to 16/18 with the current ones (which add the order-records rule). The two misses cite a near-variant of the title, or none. Vague category, current instructions: 3/6. Every answer stayed within its excerpts, and none claimed an action.

### Short answers (2026-12-07, task 13)

The instructions now ask for at most 3 short sentences (~60 words), the direct answer first, no quoted passages or "derived from" lines, and one citation; every earlier rule stays (answer only from the excerpts, refuse and offer support, no actions, plus: never mention risk scores or internal costs). `ARIA_LLM_MAX_TOKENS` went from 1024 to 350, and the model gets the best 3 sources trimmed to ~700 characters (it was up to 5 whole chunks). Before/after on the same index (`all-minilm:l6-v2`, Ollama `qwen3:4b-instruct` on CPU):

| Check | Before | After |
|---|---|---|
| `rag_eval` (74 questions): hit@3 / must-refuse refused / false refusals / decisions / scope leaks | 59/59, 12/12, 0/59, 71/71, 0 | 59/59, 12/12, 0/59, 71/71, 0 (retrieval unchanged) |
| `rag_eval --questions holdout.yaml` (16) | 10/11, 5/5, 1/11, 15/16, 0 | same |
| "Did you mean" questions answering from their own document | 32/32 | 32/32 |
| `--with-model --category vague` (6): answers citing a retrieved source | 3/6, mean 234 words | 6/6, mean 48 words (re-run with the stricter prompt-sources check: 6/6, 47) |
| `--with-model --category exact` (18): answers citing a retrieved source | 16/18 (recorded above) | 16/18, mean 35 words, same with the stricter prompt-sources check (misses: regulator servicing, "can Ask Aria cancel" — the latter correctly says it cannot act) |

No answer claimed an action. Refusals happen before the model is called, so they cannot change with the prompt (must-refuse 12/12 and 5/5 above). Latency on the local stack is in `docs/performance-and-scale.md` (Ask Aria latency).

Caveats: the threshold and weights were tuned on the same 70 questions (the held-out set checks that), and four document titles or passages were reworded during tuning because the eval showed they didn't say what they cover (warranty, privacy, damaged items, staff restocking).

## Providers

`aria_project/chatbot/providers.py` hides which service generates answers and embeddings. Pick them with settings (environment variables):

| Setting | Values | Default | Production |
|---|---|---|---|
| `ARIA_LLM_PROVIDER` | `ollama`, `claude`, `azure`, `off` (no chat model; see "No-model mode" above) | `ollama` | `azure`, `claude` or `off` (docs/deploy.md "Keeping Azure costs low") |
| `ARIA_LLM_DAILY_CALLS` | chat-model calls for the whole site per UTC day (policy answers + AI wording); `0` = none | `300` | same, or lower |
| `ARIA_EMBED_PROVIDER` | `ollama`, `fastembed` | `ollama` | `fastembed` |
| `ARIA_CLAUDE_MODEL` | a Claude model id | `claude-haiku-5-5` | same |
| `ARIA_LLM_MAX_TOKENS` | integer | `350` (answers are asked for at most 3 short sentences) | same |
| `ARIA_CLAUDE_TIMEOUT` | seconds per attempt | `60` | same |
| `ARIA_PHRASING_TIMEOUT` | seconds Ask Aria waits for the optional AI wording of a catalogue answer before showing "AI wording unavailable" | `20` | same |
| `ARIA_FASTEMBED_MODEL` | fastembed model name | `sentence-transformers/all-MiniLM-L6-v2` | same |
| `ARIA_FASTEMBED_CACHE_DIR` | directory | fastembed's temp dir | `/var/cache/aria/fastembed` in the image (baked in with `PRELOAD_EMBED_MODEL=true`) |
| `ANTHROPIC_API_KEY` | secret | empty | set in the host's secret store |
| `ARIA_AZURE_OPENAI_ENDPOINT` | `https://<resource>.openai.azure.com/` (or `.cognitiveservices.azure.com`); nothing else is accepted | empty | the Foundry resource's endpoint |
| `ARIA_AZURE_OPENAI_DEPLOYMENT` | deployment name | `aria-chat` | same |
| `ARIA_AZURE_OPENAI_API_VERSION` | dated api-version | `2024-10-21` (latest GA, checked 2026-12-07) | same |
| `ARIA_AZURE_OPENAI_MODEL` | the deployment's model, shown before consent | `gpt-4.1-mini` | same |
| `ARIA_AZURE_OPENAI_TIMEOUT` | seconds one socket operation may wait | `60` | same |
| `ARIA_AZURE_OPENAI_DEADLINE_SECONDS` | wall clock for one whole answer, checked before every read (one read can still wait up to `ARIA_AZURE_OPENAI_TIMEOUT` past it); deadline + timeout must be below `ARIA_CHAT_STREAM_LOCK_SECONDS` | `90` | same |
| `ARIA_AZURE_OPENAI_API_KEY` | secret | empty | set in the host's secret store |

- **Claude (production chat):** streams with the official `anthropic` SDK. It uses the small, cheap Haiku model at `effort: low` with a bounded `max_tokens`. The stable instructions block of the system prompt is marked for prompt caching, and the per-question excerpts follow it. Current Claude models reject sampling parameters, so no `temperature` is sent; the prompt keeps answers grounded instead. The key is read from the `ANTHROPIC_API_KEY` environment variable only. Never put it in the repo; `.env` is git-ignored.
- **fastembed (production embeddings):** runs all-MiniLM-L6-v2 in-process on the CPU (ONNX). The model downloads on first use. `manage.py warm_models` (run by the image before gunicorn) downloads and test-loads it before traffic, so no request waits for the download (each gunicorn worker still loads it from disk on its first question); build with `--build-arg PRELOAD_EMBED_MODEL=true` to bake it into the image, or point `ARIA_FASTEMBED_CACHE_DIR` at persistent storage.
- **Azure OpenAI (production chat on an Azure credit):** streams chat completions from the deployment over HTTPS with urllib (no SDK, no new dependency): `POST {endpoint}/openai/deployments/{deployment}/chat/completions?api-version=...`, header `api-key`, `stream: true`, the system blocks joined into one system message, `max_tokens` = `ARIA_LLM_MAX_TOKENS`, `temperature` 0.2, no tools. It parses the `data:` lines (`choices[0].delta.content`) until `[DONE]`; a stream that ends without a finish reason is an error, `finish_reason: length` adds the same "Answer cut short" note, and `content_filter` is an error (the visitor gets the standard failure message, never the half answer). 429, 5xx and connect-phase failures are retried (3 attempts in total), never a request Azure may already be answering; redirects are refused (they would re-send the key), each SSE line is capped at 64 KB, and the whole answer must finish within `ARIA_AZURE_OPENAI_DEADLINE_SECONDS`. With `azure` selected, the app refuses to start without a key or with an endpoint that is not an Azure OpenAI host over https. The key is read from the `ARIA_AZURE_OPENAI_API_KEY` environment variable only and never appears in a log or error message. Setup and costs: docs/deploy.md section 8, option (e).
- `anthropic` and `fastembed` are imported only when their provider is selected, so a missing package fails only that provider.

- If Claude stops at the `max_tokens` cap (`stop_reason: max_tokens`), the stream ends with "(Answer cut short — ask a narrower question or contact support.)" so a cut-off answer never reads as complete.

### Before switching production to Claude

The Claude path is covered by mocked tests only; it has not been run against the live API. Before
setting `ARIA_LLM_PROVIDER=claude` in production, run this smoke test once with your own key (repo
root, Git Bash, indexed database up; the key stays in your shell, never in a file):

```bash
read -rs ANTHROPIC_API_KEY && export ANTHROPIC_API_KEY
MSYS_NO_PATHCONV=1 docker compose run --rm --no-deps -e ARIA_LLM_PROVIDER=claude -e ANTHROPIC_API_KEY   -v "$(pwd -W)/aria_project:/app" -v "$(pwd -W)/rag:/rag:ro" django   python manage.py rag_eval --with-model --category exact --verbose
unset ANTHROPIC_API_KEY
```

Pass: the command finishes without "chat model failed" (a model that rejects `output_config`
effort, a wrong `ARIA_CLAUDE_MODEL` or a bad key stops it there), the last line reports (nearly) all
answers citing a retrieved source, and no answer line ends with the "Answer cut short" note (if some
do, raise `ARIA_LLM_MAX_TOKENS`). The container needs internet access to reach the API.

### Before switching production to Azure OpenAI

The Azure path is covered by mocked tests only (`chatbot/tests/test_azure_provider.py`). Run the same
smoke test once with your own key (repo root, Git Bash, indexed database up; the key stays in your
shell, never in a file):

```bash
read -rs ARIA_AZURE_OPENAI_API_KEY && export ARIA_AZURE_OPENAI_API_KEY
MSYS_NO_PATHCONV=1 docker compose run --rm --no-deps -e ARIA_LLM_PROVIDER=azure -e ARIA_AZURE_OPENAI_API_KEY   -e ARIA_AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com/   -v "$(pwd -W)/aria_project:/app" -v "$(pwd -W)/rag:/rag:ro" django   python manage.py rag_eval --with-model --category exact --verbose
unset ARIA_AZURE_OPENAI_API_KEY
```

Pass: as for Claude above. "HTTP 401" means a wrong key, "HTTP 404" a wrong deployment name or
endpoint, "HTTP 429" the deployment's tokens-per-minute quota.

### Interface (for new callers)

```python
from chatbot.providers import ProviderUnavailable, get_chat_provider, get_embedder

vectors = get_embedder().embed(["text one", "text two"])        # list of 384-float lists
for text in get_chat_provider().stream(
    [STABLE_INSTRUCTIONS, per_request_context],                  # str or list; first block is cached
    [{"role": "user", "content": question}],                     # ends with a user turn
    max_tokens=350,
):
    ...
```

Every failure (service down, timeout, bad response, missing package or key, unknown provider, Claude refusing, Azure's content filter) raises `ProviderUnavailable`. The chat endpoint turns it into a 503 before streaming starts, or an `error` event after. The request is sent on the first iteration, not when `stream()` is called. Providers only generate text: no tools and no database access (invariant 5). The refusal for no relevant source (invariant 6) happens before any provider is called.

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

`python manage.py migrate` creates these (`aria_project/chatbot/migrations/0001_rag_index_tables.py`), and `rag/ingest_documents.py` runs the same statements again (all `IF NOT EXISTS`). Keep the README, the migration and the indexer identical; `chatbot/tests/test_migration.py` checks the migrated schema:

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

-- full-text side of hybrid search (generated: the indexer never writes it)
ALTER TABLE rag_document_chunks ADD COLUMN IF NOT EXISTS search_vector TSVECTOR
  GENERATED ALWAYS AS (
    setweight(to_tsvector('english', title), 'A') ||
    setweight(to_tsvector('english', heading), 'B') ||
    setweight(to_tsvector('english', content), 'C')
  ) STORED;

CREATE INDEX IF NOT EXISTS idx_rag_chunks_search ON rag_document_chunks USING GIN (search_vector);

-- one row (id = 1): the embedding space every vector above belongs to
CREATE TABLE IF NOT EXISTS rag_index_meta (
  id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  embed_model TEXT NOT NULL,     -- canonical id, e.g. 'all-MiniLM-L6-v2'
  dimensions INTEGER NOT NULL,   -- 384
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

Full-text search uses Postgres built-ins only (`to_tsvector`, `to_tsquery`, GIN); no extra extension or Python dependency.

Tests: `python manage.py test chatbot` (providers are mocked, no network; the pgvector and hybrid search tests run the real SQL when the extension is available).
