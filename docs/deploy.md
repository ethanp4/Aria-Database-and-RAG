# Deploying Aria (Neon Postgres + a container host)

Nothing in this guide has been created in any cloud account yet. It describes the intended setup:

```
browser ──HTTPS──> platform proxy (TLS) ──HTTP──> Django container (gunicorn + WhiteNoise)
                                                     ├── Neon Postgres (+ pgvector), pooled connection
                                                     ├── chat model API: Azure OpenAI or Claude (answers)
                                                     └── fastembed, in-process (question embeddings)
```

- **Database:** [Neon](https://neon.com) serverless Postgres with pgvector. It holds the app tables, the
  RAG index (`rag_document_chunks`, `rag_index_meta`) and the shared cache table (`aria_cache`).
- **App:** the repo's `Dockerfile` image. It is provider-agnostic. Below are the steps for **Azure Container
  Apps** (CLAUDE.md "Azure later") and **Render** (the cheap alternative).
- **Models:** no model server in production. `ARIA_LLM_PROVIDER=azure` (Azure OpenAI, recommended on an
  Azure credit, section 8 option e) or `claude`, and `ARIA_EMBED_PROVIDER=fastembed`
  (see `rag/README.md` "Providers").

ALL DATA IS SYNTHETIC. Never load real personal data into any of these environments.

## 1. What the image does

| Piece | Where | Notes |
|---|---|---|
| Web server | `gunicorn` (`aria_project/gunicorn.conf.py`) | `gthread` workers: 2 processes × 4 threads by default (`WEB_CONCURRENCY`, `GUNICORN_THREADS`). Threads matter because a chat answer streams for up to a minute. Binds `0.0.0.0:$PORT` (default 8000). |
| Static files | WhiteNoise, `collectstatic` at **build** time | Hashed file names, gzip/brotli copies, `Cache-Control: immutable`. No bucket or CDN needed at this scale. |
| Startup | `python manage.py warm_models && exec gunicorn ...` | `warm_models` downloads and test-loads the fastembed model before gunicorn starts (in its own process: each worker still loads it from disk on its first chat question). It only warns on failure, so the shop still starts; the chatbot answers 503 until the model loads. |
| User | `aria` (uid 1000), not root | |
| Health | `GET /healthz` | `SELECT 1` on the database: `200 {"status":"ok"}` or `503`. No auth. It answers before host validation and the HTTPS redirect, so probes can call the container by IP over HTTP. With `ARIA_HEALTHZ_TOKEN` set, only a request sending it in the `X-Aria-Healthz-Token` header gets the database check; anyone else gets `200 {"status":"ok"}` and the database is not touched. Render's health check can't send custom headers, so on Render with the token set the probe is liveness-only (it never checks the database); leave the token unset there if you want the database check. |
| Guards | `DEBUG` off by default; `DJANGO_SECRET_KEY` required without DEBUG, and with DEBUG unless every `DJANGO_ALLOWED_HOSTS` entry is `localhost` / `127.0.0.1`; FakeGateway refused unless `ARIA_ALLOW_FAKE_GATEWAY=true` | The app stops at startup with a clear `ImproperlyConfigured` message. |
| Back-office sessions | `accounts/middleware.py` | Staff and admin are signed out after `ARIA_BACKOFFICE_IDLE_MINUTES` (default 30) without a request; customers keep the default session. |
| Content-Security-Policy | `SECURE_CSP` in settings (Django's CSP middleware) | No inline script or style: page scripts are static files; the head theme script uses the per-request nonce; bars use `.u-w-*` classes. Third parties are pinned to the exact jsDelivr paths (Bootstrap 5.3.8, Plotly 3.7.0 script and `dist/plotly.css`) plus Google Fonts. Changing a CDN version means changing the template SRI hash **and** `ARIA_CDN_*` in settings. Violations are reported to `POST /csp-report/` (`report-uri` and `report-to`; `core/csp_report.py`): rate limited per IP, 16 KB cap, one `WARNING` log line per report (directive, blocked URL and page without query strings); the body is never stored. |
| Documents | `/rag/documents` + `/rag/ingest_documents.py` | So the release step can (re)build the RAG index from the image. |

Build the production image with the embedding model baked in, so no container ever downloads it
at startup:

```bash
docker build --build-arg PRELOAD_EMBED_MODEL=true -t aria:$(git rev-parse --short HEAD) .
```

Without that build arg (CI does this to save the ~90 MB download), the model downloads on first start
into `ARIA_FASTEMBED_CACHE_DIR` (`/var/cache/aria/fastembed` in the image). Mount persistent storage
there, writable by uid 1000, or every cold start downloads it again.

**Dependencies added for deployment** (in `requirements.txt`, UTF-16):
- `gunicorn`: Django's `runserver` is not a production server. gunicorn is the standard, pure-Python
  WSGI server and works on any Linux container host.
- `whitenoise`: serves the collected static files from the app process with correct caching and
  compression. Otherwise we would need a separate web server or a storage bucket, and both are more moving
  parts on a single-container deploy.

## 2. Neon

### Create the project
1. Create a Neon project in the region closest to the app host (e.g. app in Azure `eastus2` or Render
   Virginia → Neon `aws-us-east-1`/`aws-us-east-2`): every query crosses that network path. Choose the
   newest Postgres version Neon offers (Django 6.1 needs a recent one; dev and CI run 18).
2. The default branch is production. Its default database is `neondb`, owned by the `neondb_owner`
   role. The owner role may `CREATE EXTENSION vector`, which the first `migrate` does
   (`chatbot/migrations/0001_rag_index_tables.py`). pgvector is available on every Neon plan.
3. Copy both connection strings from **Connect**:
   - **pooled:** host contains `-pooler` (`ep-xxx-pooler.<region>.aws.neon.tech`). The app uses it.
   - **direct:** the same host without `-pooler`. Use it for migrations, ingest, seed and `pg_dump`.
   Both need `?sslmode=require`. Settings add `sslmode=require` to any `DATABASE_URL` that has none.

### Why two connection strings
Neon's pooled endpoint is PgBouncer in **transaction mode**. Each transaction can land on a different
server connection, so session state does not carry over. Not supported over the pooled connection:
session-level `SET` (PgBouncer only restores a few parameters, such as `TimeZone` and
`client_encoding`), SQL `PREPARE`, `LISTEN/NOTIFY`, `WITH HOLD` cursors, session advisory locks, and
`CREATE INDEX CONCURRENTLY`. What that means here:

- `DISABLE_SERVER_SIDE_CURSORS` is set automatically when the host contains `-pooler`. Django's
  `.iterator()` then fetches client-side, so no cursor outlives its transaction. Override it with
  `DB_DISABLE_SERVER_SIDE_CURSORS`.
- Nothing in the app uses `LISTEN`, advisory locks or session `SET`. Row locks (`select_for_update`) are
  transaction-scoped and work through the pooler, so checkout invariants 2 and 4 hold.
- **Migrations, ingest and seeding use the direct host.** They run long DDL transactions, and future
  `AddIndexConcurrently` migrations (accounts 0007, orders 0005/0006/0007, products 0006, refunds 0004)
  can't run through PgBouncer.
  `seed_business --verify-only` streams 120k orders with `.iterator()`, which works best with a real
  server-side cursor.

Connections: `CONN_MAX_AGE=60` (`DB_CONN_MAX_AGE`) keeps a connection per gunicorn thread for a minute,
which avoids a TLS handshake per request. `CONN_HEALTH_CHECKS=True` replaces connections Neon dropped
while it was scaled to zero, instead of failing the request.

### Free plan limits (checked 2026-12-06 on neon.com/pricing; re-check before relying on them)
| Limit | Free |
|---|---|
| Compute | 100 CU-hours per project per month, autoscaling up to 2 CU |
| Storage | 1 GB per project (20 GB across projects) |
| Branches | 10 per project |
| Scale to zero | after 5 minutes idle, cannot be disabled |
| Restore window | 6 hours |
| Egress | 5 GB per project per month |

Fit: the full `seed_business` scenario (120k orders, 60k customers, 12 months) takes about **255 MB**
in Postgres (measured on the dev database), and the RAG index is under 1 MB. Both fit in 1 GB. A
continuously awake 0.25 CU compute uses about 180 CU-hours a month, so the free compute only lasts if
the database actually sleeps (see the probe advice below).

### Staging with branches
A Neon branch is a copy-on-write clone of a parent branch: instant, and storage is only charged for
changes. Suggested layout:
- `main`: production data.
- `staging`: branched from `main`. Run every release's migrations here first, against a
  copy of real data. Reset it to its parent (**Branches → Reset from parent**) to start over.
- `demo`: optional, seeded with `seed_business` for analytics demos. It stays separate, so the
  synthetic 120k orders never mix with production.

Each branch has its own pooled and direct connection strings. Point the staging app at
`staging` and run the release steps there first.

## 3. Configuration (environment variables and secrets)

Set these as platform **secrets** (Azure Container Apps secrets / Key Vault references, Render secret
env vars), never in the image or the repo:

| Variable | Secret? | Production value |
|---|---|---|
| `DJANGO_SECRET_KEY` | **yes** | 50+ random characters (`python -c "import secrets; print(secrets.token_urlsafe(64))"`) |
| `DATABASE_URL` | **yes** | Neon **pooled** string, `...-pooler...neon.tech/neondb?sslmode=require` |
| `ANTHROPIC_API_KEY` | **yes** | Claude API key, only with `ARIA_LLM_PROVIDER=claude` (read from the environment only; chatbot/providers.py) |
| `ARIA_AZURE_OPENAI_API_KEY` | **yes** | Azure OpenAI key, only with `ARIA_LLM_PROVIDER=azure` (read from the environment only; never logged). How to get it: section 8, option (e) |
| `EMAIL_HOST_PASSWORD` | **yes** | SMTP relay password (if `ARIA_EMAIL_BACKEND=smtp`) |
| `DJANGO_ALLOWED_HOSTS` | no | the site's host names, comma-separated (e.g. `aria.example.com,aria-web.onrender.com`) |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | no | the same hosts with scheme: `https://aria.example.com` |
| `ARIA_TRUSTED_PROXY_HOPS` | no | `1` on Azure Container Apps and Render (see below) |
| `ARIA_TRUSTED_PROXY_CIDRS` | no | optional: the proxy's address range, if the platform documents one (comma-separated; a malformed value stops the app at startup) |
| `ARIA_CACHE_MAX_ENTRIES` | no | rows the `DatabaseCache` table may hold before Django culls a third (default 100000; see "Rate limits") |
| `ARIA_LLM_PROVIDER` / `ARIA_EMBED_PROVIDER` | no | `azure` or `claude` / `fastembed`; `off` runs with no chat model at all (section 8) |
| `ARIA_LLM_DAILY_CALLS` | no | chat-model calls for the whole site per UTC day (policy answers + AI wording); default `300`, `0` = none. At the cap Ask Aria answers without the model until 00:00 UTC (section 8) |
| `ARIA_CLAUDE_MODEL` | no | default `claude-haiku-5-5` |
| `ARIA_AZURE_OPENAI_ENDPOINT` | no | with `azure`: `https://<resource>.openai.azure.com/` (the resource's endpoint, not secret). Only `https` hosts on `*.openai.azure.com` or `*.cognitiveservices.azure.com`, with no path, are accepted; anything else, or a missing key, stops the app at startup |
| `ARIA_AZURE_OPENAI_DEPLOYMENT` | no | the deployment name in Azure AI Foundry; default `aria-chat` |
| `ARIA_AZURE_OPENAI_API_VERSION` | no | default `2024-10-21`, the latest GA dated data-plane inference version on Microsoft Learn (checked 2026-12-07; chatbot/providers.py cites the page) |
| `ARIA_AZURE_OPENAI_MODEL` | no | the model behind the deployment, shown to visitors before they consent; default `gpt-4.1-mini`. Change it if you redeploy another model |
| `ARIA_AZURE_OPENAI_TIMEOUT` | no | seconds one socket operation may wait; default `60`. It is clamped to what is left of the deadline when the request opens, but a single read that starts near the deadline can still wait up to this long past it, so `ARIA_AZURE_OPENAI_DEADLINE_SECONDS` + this must stay below `ARIA_CHAT_STREAM_LOCK_SECONDS` (checked at startup) |
| `ARIA_AZURE_OPENAI_DEADLINE_SECONDS` | no | wall-clock limit for one whole Azure answer (retries and streaming included), checked before every read; default `90`. Deadline + `ARIA_AZURE_OPENAI_TIMEOUT` must be below `ARIA_CHAT_STREAM_LOCK_SECONDS` (90 + 60 < 180), or the app stops at startup |
| `ARIA_ALLOW_FAKE_GATEWAY` | no | `true` **only for a demo deployment** (see below) |
| `ARIA_EMAIL_BACKEND`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_USE_TLS`, `DEFAULT_FROM_EMAIL` | no | `smtp` and the relay's settings. The default `console` only logs emails, and `check --deploy` reports it (mail.E001) |
| `WEB_CONCURRENCY`, `GUNICORN_THREADS` | no | processes × threads; default 2 × 4. Each process holds the embedding model (~100–200 MB RAM). Keep processes at about the container's vCPU count (docs/performance-and-scale.md) |
| `GUNICORN_MAX_REQUESTS`, `GUNICORN_KEEPALIVE` | no | worker recycling (default 0 = off) and keep-alive seconds (default 5). If you turn recycling on, also set keep-alive to 0, or the surviving worker keeps all connections (docs/performance-and-scale.md, soak) |
| `ARIA_ANALYTICS_ROLLUPS` | no | default on: long-range analytics read the daily rollups; `false` reads raw orders |
| `DJANGO_HSTS_SECONDS` | no | default one year; use `3600` for the first deploy on a new custom domain |
| `ARIA_CHAT_DAILY_LIMIT` | no | policy-chatbot questions per account per UTC day; default `100` |
| `ARIA_CHAT_STREAM_LOCK_SECONDS` | no | one open chatbot answer per account; a lock left by a crashed worker frees itself after this; default `180` (keep it above `GUNICORN_TIMEOUT`) |
| `ARIA_ASSISTANT_GUEST_DAILY_LIMIT` | no | Ask Aria questions a guest may ask per UTC day, per session and per IP; default `200` |
| `ARIA_BACKOFFICE_IDLE_MINUTES` | no | staff/admin idle sign-out; default `30` |
| `ARIA_HEALTHZ_TOKEN` | yes, optional | leave unset unless you want the database check private; when set, give the platform's health probe the header `X-Aria-Healthz-Token: <value>` |
| `ARIA_EMAIL_VERIFY_MAX_AGE_HOURS` | no | how long an email verification link works; default `72` |

Defaults you normally leave alone: `DJANGO_DEBUG` (unset = False), `ARIA_HTTPS` (on without DEBUG:
SSL redirect, secure cookies, HSTS), `ARIA_CACHE_BACKEND` (`database` without DEBUG),
`DB_CONN_MAX_AGE` (60), `ARIA_LOG_LEVEL` (WARNING). Leave the development-only variables unset:
`SAMPLE_ACCOUNT_PASSWORD`, `SAMPLE_STAFF_PASSWORD`, `DEFAULT_ADMIN_*`, `DEFAULT_STAFF_*`, `ARIA_ENABLE_DJANGO_ADMIN` (unset = the stock
Django admin at `/admin/` is not mounted; compose turns it on for development).

**Trusted proxy.** Both platforms end TLS at their proxy, which forwards plain HTTP and appends the
client address to `X-Forwarded-For`. With `ARIA_TRUSTED_PROXY_HOPS=1`:
- Django trusts `X-Forwarded-Proto` for the HTTPS redirect and secure cookies. Without it, every request
  looks like HTTP and `SECURE_SSL_REDIRECT` loops.
- The rate limiter (`core/ratelimit.py`) uses the rightmost `X-Forwarded-For` entry instead of the proxy's
  address. Without it, every visitor shares one rate-limit bucket.

Entries a client adds itself are ignored, because they come before the proxy's entry. If a platform puts
two proxies in front (e.g. a CDN plus a load balancer), set `2`. The container must not be reachable
except through the proxy. Otherwise also set `ARIA_TRUSTED_PROXY_CIDRS`. The hop count of 1 for both
platforms is our reading of their docs. It was not measured on a live deployment, so check it on the
first deploy: two requests from different networks must not share a rate-limit bucket.

**Abuse and cost limits.** Fixed-window limits on the shared cache (`core/ratelimit.py`, override
per scope in code with `ARIA_RATE_LIMITS`): failed sign-ins (app and `/admin/`, see "Sign-in lockouts"
below), registrations 10 per hour per IP, policy-chatbot questions 20 per 10 min per
account and per IP plus `ARIA_CHAT_DAILY_LIMIT` per account per day, Ask Aria catalogue questions
40 per 10 min per session and IP. A signed-in account may have one chatbot answer streaming at a time
and each session one AI-wording call (a second request gets 429 or a "busy" note), so a few users
cannot hold all `WEB_CONCURRENCY` x `GUNICORN_THREADS` workers.

**Sign-in lockouts.** Failed sign-ins count in three buckets over 15 minutes: 10 per (client IP,
username) pair, 30 per IP across usernames, and a loose 100 per username across all IPs. Counting per
username alone would let anyone lock a staff or admin account out (and stop refund handling) by sending
10 wrong passwords, so the strict limit is the pair: an attacker locks only their own IP for that
username, and the real user can still sign in from elsewhere. The cost is that a distributed attacker
gets 10 guesses per IP (bounded by the 100-per-username cap, which can lock a username everywhere but
takes 100 requests rather than 10). The locked user sees the same neutral message whichever bucket
tripped ("Too many sign-in attempts from here or for this account. Wait 15 minutes or ask an admin to
unlock."). **Shared networks:** everyone behind one office or store NAT shares a public IP, so 30
failed sign-ins there in 15 minutes (from all staff together) lock sign-in for the whole office for
the rest of the window; unlock that IP with `--ip`. To unlock (from the container, e.g.
`az containerapp exec` or the Render shell):

    python manage.py clear_login_limits --username alice     # one username, all IPs
    python manage.py clear_login_limits --ip 203.0.113.9     # one IP, all usernames
    python manage.py clear_login_limits --all                # everyone

A wrong `ARIA_TRUSTED_PROXY_HOPS` makes every visitor look like the proxy's single address, so the
per-IP bucket (30 failures) becomes shared by the whole site and a few mistyped passwords lock everyone
out of sign-in. If that happens, fix the hop count and run `clear_login_limits --all`.

**FakeGateway.** Payments are still the temporary `FakeGateway` (test cards, no money moves;
`docs/follow-ups.md`). The app refuses to start with it unless `ARIA_ALLOW_FAKE_GATEWAY=true`. Set that
only for a demo deployment with synthetic data, which is the only kind this project can run until a real
gateway (Stripe) is wired.

**Shared cache.** Rate limits and the analytics / popular-products caches need one cache for all
replicas. Production uses Django's `DatabaseCache` (table `aria_cache`, created by `createcachetable`),
so there is no Redis to run. Increments are read-then-write, so two simultaneous requests can both count
as one. That is acceptable for abuse limits. Revisit with Redis if the limits must be exact.

The sign-in "generation" keys written by `clear_login_limits` (`rl:login:gen:*`) are stored with no
timeout, so they only disappear if `DatabaseCache` culls them. It does that when the table passes
`MAX_ENTRIES` (100000 by default, `ARIA_CACHE_MAX_ENTRIES` to change it; Django deletes a third of the
rows once exceeded), and a culled key silently re-locks a cleared username or IP. Keep `MAX_ENTRIES` well
above the number of live rate-limit and analytics keys and re-run `clear_login_limits` if a cleared
account is locked again.

In development the cache is per-process local memory, so running `clear_login_limits` in another
process (or a `docker compose exec`) does not affect a running dev server: restart the server to
clear its limits.

## 4. Release steps (every deploy, before the new revision takes traffic)

Run them from the **new image** with the **direct** Neon connection string:

```bash
# DATABASE_URL = direct host (no -pooler)
python manage.py migrate --noinput
python manage.py createcachetable            # idempotent; creates aria_cache on first deploy
# (re)build the RAG index when documents changed (first deploy: always)
ARIA_EMBED_PROVIDER=fastembed python /rag/ingest_documents.py
# first deploy, and after restoring a backup or any reseed: (re)build the analytics daily rollups
python manage.py refresh_analytics_rollups --rebuild
# any release whose migrations add a rollup table (they forget the covered range: analytics 0002,
# 0003): refresh right after migrate, or every tab reads raw orders until the nightly job
python manage.py refresh_analytics_rollups
# once, on a database seeded before the per-type product photos (dry run first: no --apply)
python manage.py fill_product_images --apply
```

- **Scheduled jobs** (Container Apps scheduled jobs, Render Cron Jobs or cron; all with the direct
  connection string):

  | When | Command | Why |
  |---|---|---|
  | daily, after midnight site time | `python manage.py refresh_analytics_rollups` | analytics rollups + warm tab caches (below) |
  | every 15 minutes (hourly on a demo, section 8) | `python manage.py sweep_pending_payments --older-than 30m` | closes orders stuck in `PENDING_PAYMENT` (a crash or lost request mid-checkout): voids any authorization it finds, marks the order `PAYMENT_FAILED` and writes an `order_events` row. Never touches confirmed orders, skips rows a running checkout holds, idempotent (`orders/sweep.py`). A void the gateway does not confirm leaves the payment `VOID_FAILED` on the admin **Payment follow-ups** page (`/staff/payments/follow-ups/`). `--dry-run` lists without changing anything |
  | daily | `python manage.py clearsessions` | Django never deletes expired sessions by itself; the `django_session` table grows with every visitor |
  | hourly (skip on a demo, section 8) | `python manage.py shell -c "from django.db import connection; from django.utils import timezone; connection.cursor().execute('DELETE FROM aria_cache WHERE expires < %s', [timezone.now()])"` | optional: `DatabaseCache` deletes an expired row only when that key is read again or when a write finds the table over `MAX_ENTRIES` (it then removes expired rows first, and a third of the live ones if still over). Rate-limit buckets are never read again once their window has passed, so they pile up until a cull; this removes them early. Keys with no timeout (sign-in generations) never expire and stay |

- Schedule `python manage.py refresh_analytics_rollups` **daily** shortly after midnight site time,
  with the direct connection string (Container Apps scheduled job, Render Cron Job or cron; commands in
  docs/performance-and-scale.md, "Scheduling the rollups"). If it stops running, most tabs stay
  correct but get slower, with one exception: the Operations pipeline counts for orders placed more
  than 3 days ago stay frozen at the last refresh (a status snapshot; the tab shows when it was last
  refreshed), so they can disagree with the live "Waiting to ship" figure. It also warms the admin analytics caches for the default
  filters afterwards, so give the job a timeout of several minutes at full scale.
- **Index migrations run `CREATE INDEX CONCURRENTLY`** (non-atomic migrations: accounts 0007, orders
  0005, 0006 and 0007, products 0006, refunds 0004). They don't block writes, but if one is interrupted (timeout,
  lost connection, release job killed) Postgres leaves an **INVALID** index behind and Django does not
  record the migration, so the next `migrate` fails with "relation ... already exists". Recover:
  ```sql
  -- list invalid indexes
  SELECT indexrelid::regclass FROM pg_index WHERE NOT indisvalid;
  -- drop each one the interrupted migration created, e.g.
  DROP INDEX CONCURRENTLY IF EXISTS idx_orders_email_trgm;
  ```
  then run `python manage.py migrate` again. Operations of that migration that had already finished
  are not undone, so if the rerun reports an index that exists and **is** valid, drop it the same way
  and rerun. Run the release with the direct host (a pooler in transaction mode can't run
  `CONCURRENTLY`).

- `migrate` creates the `vector` extension and the RAG tables (if the indexer hasn't already). All of
  it is `IF NOT EXISTS`, so it is safe on databases indexed before the migration existed.
- The chatbot answers 503 (`re-index required`) until `ingest_documents.py` has written
  `rag_index_meta`. It fails closed and never guesses.
- Then check: `curl https://<host>/healthz` → `{"status": "ok", ...}`, and ask the chatbot a policy
  question.

Optional, **demo/staging branch only** (never a database with real customers; the command
refuses to run on a database that already has orders or products):

```bash
python manage.py seed_business --password '<customer demo password>'     --staff-password '<different staff/admin password>' --scale 1   # ~120k orders, a few minutes
```

Staff and admin accounts get `--staff-password` (required, must differ from the customers' password
and pass the validators). The seed is random unless `--seed` is given; note the printed seed if you
need to rebuild the same data set.

Use `--scale 0.1` for a lighter demo. Seeding runs one long transaction, so use the direct host.

Before the first deploy, also run `python manage.py check --deploy` with the production environment.
CI runs it with production-like values. `security.W021` (HSTS preload) is silenced on purpose: preload
is a one-way commitment for a whole domain.

## 5. Azure Container Apps

Prerequisites: Azure CLI with `az extension add --name containerapp`. Names below are placeholders.

```bash
RG=aria-rg; LOC=eastus2; ACR=ariaregistry; ENV=aria-env; APP=aria-web
az group create -n $RG -l $LOC
az acr create -g $RG -n $ACR --sku Basic
az acr build -r $ACR -t aria:$(git rev-parse --short HEAD) --build-arg PRELOAD_EMBED_MODEL=true .
az containerapp env create -g $RG -n $ENV -l $LOC

az containerapp create -g $RG -n $APP --environment $ENV \
  --image $ACR.azurecr.io/aria:<sha> --registry-server $ACR.azurecr.io \
  --ingress external --target-port 8000 \
  --cpu 0.5 --memory 1.0Gi --min-replicas 0 --max-replicas 2 \
  --secrets django-secret=<...> database-url=<pooled url> anthropic-key=<...> \
  --env-vars DJANGO_SECRET_KEY=secretref:django-secret DATABASE_URL=secretref:database-url \
    ANTHROPIC_API_KEY=secretref:anthropic-key ARIA_LLM_PROVIDER=claude ARIA_EMBED_PROVIDER=fastembed \
    WEB_CONCURRENCY=1 ARIA_LLM_DAILY_CALLS=300 \
    ARIA_TRUSTED_PROXY_HOPS=1 DJANGO_ALLOWED_HOSTS=<app>.<env-id>.<region>.azurecontainerapps.io \
    DJANGO_CSRF_TRUSTED_ORIGINS=https://<app>.<env-id>.<region>.azurecontainerapps.io \
    ARIA_ALLOW_FAKE_GATEWAY=true
```

- **Chat with Azure OpenAI** (section 8, option e): instead of `anthropic-key`, add the secret
  `azure-openai-key=<key>` and set `ARIA_LLM_PROVIDER=azure ARIA_AZURE_OPENAI_API_KEY=secretref:azure-openai-key
  ARIA_AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com/ ARIA_AZURE_OPENAI_DEPLOYMENT=aria-chat`.
- **Size and replicas:** the values above are the low-cost demo setup from section 8 (scale to zero,
  at most 2 replicas, the smallest size that fits). Real traffic at the 1M transactions/month target
  needs 2 always-on 2-vCPU replicas instead (docs/performance-and-scale.md section 8).
- **Direct connection secret:** the release job and the scheduled jobs below use the **direct**
  (non-pooled) Neon string. Store it once as its own secret:
  `az containerapp secret set -g $RG -n $APP --secrets database-url-direct=<direct url>` and, for each
  job, `--secrets database-url-direct=<direct url>` on `az containerapp job create` (jobs have their own
  secrets), then `--env-vars DATABASE_URL=secretref:database-url-direct`.
- **Jobs and the chat provider:** every `manage.py` command, jobs included, runs the startup checks.
  With `ARIA_LLM_PROVIDER=azure` and no `ARIA_AZURE_OPENAI_API_KEY`, the release, sweep and rollup
  jobs would stop at startup. Jobs never call the chat model, so set `ARIA_LLM_PROVIDER=off` on each
  job (`--env-vars ARIA_LLM_PROVIDER=off`), or give the job the key secret as well.
- **Release job:** create a manual Container Apps **job** from the same image with
  `DATABASE_URL=secretref:database-url-direct` and command
  `sh -c "python manage.py migrate --noinput && python manage.py createcachetable && python manage.py refresh_analytics_rollups"`
  (add `--rebuild` to the refresh on the first deploy or after a restore, section 4). Start it
  (`az containerapp job start`) before switching traffic to the new revision. Add the ingest command
  when documents changed.
- **Probes:** set a **startup** probe (and optionally a readiness probe) on HTTP `/healthz`, port 8000,
  and keep the **liveness** probe on TCP 8000. Every `/healthz` call that reaches the database wakes
  Neon, so an HTTP liveness probe every 10 seconds would keep the database awake for as long as a
  replica runs. (Unverified expectation: Container Apps probes go to running replicas, not through
  ingress, so they should not by themselves stop a min-0 app from scaling to zero; external uptime
  monitors do. Check the replica count on the first deploy.)
- **Revisions:** single revision mode. A new image creates a new revision. Roll back by reactivating the
  previous revision. Migrations must stay backward compatible for one release, so the old revision keeps
  working against the new schema. In practice: a new NOT NULL column needs a database default
  (`db_default=`, not only `default=`, which Django drops after the AddField), or the old revision's
  INSERTs fail between `migrate` and the traffic switch and after a rollback
  (`core/test_rollback_defaults.py` lists this release's columns).
- `.github/workflows/cd-azure.yml` is still a manual-only stub (`docs/ci-cd.md`). It targets App Service
  today; point it at `az containerapp update --image ...` when this is set up.

## 6. Render

1. **New → Web Service → Deploy an existing image** (push the image to a registry first) or **Build from
   the repo's Dockerfile**. Render sets `PORT`, and gunicorn binds to it.
2. **Instance:** at least 1 GB RAM if the chatbot is enabled (fastembed + 2 workers). On 512 MB use
   `WEB_CONCURRENCY=1`.
3. **Environment:** the variables in section 3, with `ARIA_TRUSTED_PROXY_HOPS=1` and
   `DJANGO_ALLOWED_HOSTS=<service>.onrender.com`.
4. **Health check path:** `/healthz`. Render calls it every few seconds and every call wakes Neon, so
   the database never sleeps and the free compute hours run out; on a demo either clear the health
   check path (Render then checks only that the port answers) or accept the always-on Neon cost.
   Render's health check can't send custom headers, so with `ARIA_HEALTHZ_TOKEN` set it gets the
   token-less `200` and never checks the database; leave the token unset on Render if you want it to.
5. **Pre-deploy command** (paid instance types):
   `sh -c "python manage.py migrate --noinput && python manage.py createcachetable && python manage.py refresh_analytics_rollups"`
   (`--rebuild` on the first deploy or after a restore), with
   `DATABASE_URL` pointing at the direct host. Render applies the service's environment to the
   pre-deploy command too, so either set a separate `DATABASE_URL` override for it (e.g. wrap with
   `DATABASE_URL=$DIRECT_DATABASE_URL`, storing the direct string as `DIRECT_DATABASE_URL`) or run the
   release steps from your machine against the direct host. On the free instance type, run them from
   your machine.
6. The ingest and optional seed steps (section 4) run from your machine or a Render **one-off job**
   with the same image.
7. **Cron Jobs** (section 4, "Scheduled jobs"): one Render Cron Job service per schedule, same image,
   with `DATABASE_URL` set to the direct string.

## 7. Cost notes (prices checked 2026-12-06; check current pricing before deciding)

| Item | Low-traffic demo | Notes |
|---|---|---|
| Neon | $0 on Free | 100 CU-hours/month only if the database can sleep. Launch plan is pay-as-you-go: $0.106 per CU-hour, $0.35 per GB-month storage. |
| Azure Container Apps | ~$0 with `--min-replicas 0` | Monthly free grant per subscription: 180,000 vCPU-seconds, 360,000 GiB-seconds, 2M requests. Scale to zero means a cold start (container start + model load) on the first request. ACR Basic is a small fixed monthly fee. |
| Render | $0 free instance (512 MB, sleeps when idle) / $7 a month (512 MB, always on) / $25 a month (1 CPU, 2 GB) | Persistent disk $0.25 per GB-month (not needed with `PRELOAD_EMBED_MODEL=true`). |
| Claude API | per token | Haiku, `effort: low`, `max_tokens` 350, cached instructions block. A refusal (no relevant source) never calls the model. |
| Azure OpenAI (`gpt-4.1-mini`) | per token, on the Azure bill | `max_tokens` 350, temperature 0.2. Same guardrails as Claude: refusals never call it, the daily cap applies. No price is stated here; see the Azure OpenAI pricing page. |
| Email | provider-dependent | Needed before real customers: order confirmations and guest order links. |

The biggest hidden cost is **keeping things awake**. Health probes, uptime monitors and
`--min-replicas 1` keep both the container and Neon compute billing. For a portfolio demo, accept
cold starts. For real traffic (the 1M transactions/month target), expect an always-on app replica and a
paid Neon plan.

## 8. Keeping Azure costs low

For a demo or portfolio deployment on a small Azure credit (for example $100). The short version:

- Set budget alerts at $25 / $50 / $75 before creating anything else.
- Use one Container App with **min replicas 0, max replicas 2, 0.5 vCPU / 1 GiB**, `WEB_CONCURRENCY=1`.
- Run embeddings in-process (fastembed, already the production setting). Run no model server on Azure.
- Run the chat model as `ARIA_LLM_PROVIDER=azure` (Azure OpenAI `gpt-4.1-mini`, option (e) below), or `off`,
  capped by `ARIA_LLM_DAILY_CALLS`.
- Put the database on Neon's free plan. Neon bills separately, not against Azure credit.
- Check spending once a week (checklist below).

Sources were checked on 2026-12-07; prices and grants change, so check them again before relying on them:
[Container Apps pricing](https://azure.microsoft.com/en-us/pricing/details/container-apps/),
[Container Apps CPU/memory sizes](https://learn.microsoft.com/en-us/azure/container-apps/containers),
[Cost Management budgets](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-acm-create-budgets),
[Claude models in Microsoft Foundry](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/use-foundry-models-claude).
The per-second Container Apps rates did not appear on the pricing page when it was fetched. This
section therefore gives no dollar figures for compute. Use the
[Azure pricing calculator](https://azure.microsoft.com/en-us/pricing/calculator/) with the sizes below.

### Budget alerts at $25 / $50 / $75

In the portal: **Cost Management → Budgets → Add**, with the subscription as the scope. Use a monthly
reset and an amount of $100 (the credit). Add **actual cost** alerts at 25 %, 50 % and 75 %
($25 / $50 / $75), plus a **forecasted** alert at 100 % that warns early when the month's trend will use
up the credit. A budget allows up to five thresholds. Add `azure-noreply@microsoft.com` to your safe
senders.

Know the limits of budgets (from the Cost Management page above):

- A budget only notifies. "Resources aren't affected, and your consumption isn't stopped."
- Cost data arrives 8-24 hours late, and budgets are evaluated every 24 hours, so an alert can come a
  day or more after the spending. The app's own daily cap (below) is what stops a runaway chat bill
  on the same day.
- A new subscription can take up to 48 hours before budgets can be created.

Some credit offers may come with their own spending limit that disables resources when the credit
runs out (unverified: not from a cited source). Whether yours has one, and whether it is on, depends
on the offer. Check it under **Cost
Management + Billing** for your subscription; don't assume it.

### Container Apps: scale to zero, at most 2 replicas, smallest size that fits

```bash
az containerapp update -g $RG -n $APP --cpu 0.5 --memory 1.0Gi --min-replicas 0 --max-replicas 2 \
  --set-env-vars WEB_CONCURRENCY=1 GUNICORN_THREADS=4
```

- **Size.** On the Consumption plan, CPU and memory come in fixed pairs: 0.25 vCPU / 0.5 GiB,
  0.5 / 1.0, 0.75 / 1.5 and so on. A *Consumption only* environment allows at most 2 vCPU / 4 GiB.
  Each gunicorn process holds the fastembed model (~100-200 MB) next to Django, so use one process
  (`WEB_CONCURRENCY=1`) with 4 threads on **0.5 vCPU / 1 GiB**. 0.25 / 0.5 GiB may also fit one
  process (Render's 512 MB note in section 6), but it has not been measured. Watch the replica's
  memory metric on the first deploy before going smaller.
- **Free grant.** The pricing page gives the first 180,000 vCPU-seconds, 360,000 GiB-seconds and
  2 million requests per subscription per month free. At 0.5 vCPU / 1 GiB, that covers about
  **100 hours** of one awake replica a month (180,000 / 0.5 = 360,000 s; 360,000 / 1 = 360,000 s).
  A month has about 730 hours, so `--min-replicas 1` at this size uses up the grant in about four
  days and pays for the rest of the month. With min 0, the replica only runs while people use the site.
- **Max 2** caps what a traffic spike or a bot can cost: at most two small replicas, however much
  traffic arrives. The rate limits (section 3) keep a single client from monopolising them.
- **Min 0 vs the sizing in docs/performance-and-scale.md section 8.** Task 19 measured about
  110-115 req/s per **2-vCPU** replica and recommends **min 2 x (2 vCPU, 4 GiB)**, always on, for the
  1M transactions/month peak. That is the right setup for real traffic, and it is far beyond a $100
  credit: two always-on 2-vCPU replicas use about 10.5 million vCPU-seconds a month
  (2 x 2 x 2,628,000 s), against a free grant of 180,000. For a demo the trade-off is:

  | Setting | Cost | What visitors notice |
  |---|---|---|
  | **min 0** (recommended here) | nothing while idle; the free grant covers ~100 awake hours at 0.5 vCPU / 1 GiB | the first request after an idle spell waits for a cold start: image pull, container start and `warm_models` loading fastembed. Not measured on Azure yet; expect seconds to tens of seconds and measure it on the first deploy |
  | min 1 | one replica billed around the clock, beyond the free grant after ~4 days | no cold starts; the database still sleeps if nothing queries it |
  | min 2 x 2 vCPU (performance doc) | always-on peak capacity | built for the 1M transactions/month target; not for a credit budget |

  A 0.5-vCPU replica handles only a fraction of the measured 2-vCPU throughput, which is plenty for
  a demo. Before real traffic, follow the performance doc instead.
- **Things that keep it awake.** Uptime monitors or a bot hitting the site through ingress stop
  scale-to-zero, and `/healthz` also wakes Neon. Platform probes go straight to running replicas, so
  they shouldn't keep a min-0 app awake, but an HTTP probe on `/healthz` queries Neon for as long as a
  replica runs (an expectation, not verified on Azure; section 5). Keep the liveness probe on TCP and
  don't add external pingers to a demo.
- **Logs.** `az containerapp env create` sends logs to Azure Monitor by default. A Log Analytics
  workspace (`--logs-destination log-analytics`) can add ingestion charges (the CLI reference says
  "Extra billing may apply"). Keep `ARIA_LOG_LEVEL=WARNING` (the default).
- **Registry.** ACR Basic is a fixed monthly fee even with zero traffic (section 7). Delete old image
  tags now and then.
- **When the demo is over**, delete the whole resource group (`az group delete -n $RG`). Deleting it
  is the only way to be sure nothing keeps billing.

### Embeddings: in-process, no extra service

`ARIA_EMBED_PROVIDER=fastembed` runs the embedding model inside the Django container on its CPU, so
there is no second service to pay for. Build with `--build-arg PRELOAD_EMBED_MODEL=true` so the model is
in the image. That way a cold start doesn't download it again (`rag/README.md`, "Providers").

### Chat model options

| Option | Cost on a $100 credit | Trade-offs |
|---|---|---|
| **(a) Ollama on Container Apps CPU, scale to zero** | a second Container App. `qwen3:4b-instruct` (Q4_K_M) is a 2.5 GB download ([ollama.com](https://ollama.com/library/qwen3:4b-instruct), checked 2026-12-07). With runtime and context it needs about **2 vCPU / 4 GiB**, the largest size a Consumption-only environment allows (our estimate, not measured on Azure). At that size the free grant covers about **25 awake hours** a month (180,000 / 2 vCPU = 90,000 s; 360,000 / 4 GiB = 90,000 s), shared with the web app | **slow**: on a laptop CPU, warm answers took ~6 s and a cold model load ~30-40 s (docs/performance-and-scale.md section 11). A shared cloud vCPU is unlikely to be faster. **Cold starts** stack up: the Ollama app starts, then loads 2.5 GB, on the first question after idle. Needs internal ingress and `OLLAMA_BASE_URL` pointing at it. Bake the model into the image (images up to 8 GB) or it downloads again on every cold start |
| **(b) GPU (serverless GPU / GPU workload profiles)** | billed per second **on top of** the vCPU and memory charges (pricing page) | **avoid on $100.** A GPU left running, or one that doesn't scale in, can use up the credit quickly |
| **(c) Claude via Azure AI Foundry** | billed through **Azure Marketplace**, not as Azure compute. Microsoft's Foundry page (updated 2026-11-24) lists as **not supported**: "Azure subscriptions that don't have an active pay-as-you-go billing method (for example, student, free trial, or startup credit–based accounts)" and "Sponsored subscriptions that only use Azure credits". It also says: "If you have an account with a credit card on file, the credit card will be charged instead of Azure Credits." | **Assume the $100 credit does not pay for Claude**, and verify for your own subscription type before deploying. Also, Aria does not call Claude through Foundry (only Azure OpenAI, option e). With `claude` it calls Anthropic's API directly (`ANTHROPIC_API_KEY`, `chatbot/providers.py`), which Anthropic bills, never Azure. Switching to Foundry would need a code change (the SDK's Foundry client and base URL), and nothing for it is built |
| **(d) `ARIA_LLM_PROVIDER=off`** | **$0** for the model | Ask Aria still answers catalogue questions (size, stock, price, compatibility) and the customer's own order status, without the model. Policy questions get the cited policy sections themselves, with the note "AI answers are switched off on this site — here are the policy sections." No consent question is shown, and refusals (no relevant source) are unchanged |
| **(e) Azure OpenAI `gpt-4.1-mini` on your credit (`ARIA_LLM_PROVIDER=azure`)** | per token, billed to the Azure subscription as an Azure service (not through Marketplace like option c). Small: at most ~1,000 tokens in and 350 out per call, and at most `ARIA_LLM_DAILY_CALLS` calls a day. No price is stated here; check the Azure OpenAI pricing page and the resource's cost in Cost Management | **Recommended for this subscription (Azure for Students).** `gpt-4o-mini` could not be deployed on it; `gpt-4.1-mini` as a **GlobalStandard** deployment had quota and is deployed as `aria-chat` in the subscription's Foundry resource. Fast hosted answers with no model server. The visitor is asked first and told the text goes to Microsoft Azure OpenAI (chatbot/consent.py). Microsoft lists `gpt-4.1-mini` version `2025-04-14` as retiring on **2027-04-14** ([Foundry Models lifecycle](https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirements), checked 2026-12-07); GlobalStandard deployments are then auto-upgraded to the replacement model, so re-check the provider (and `ARIA_AZURE_OPENAI_MODEL`) before that date |

**Recommendation for this subscription:** (e) `azure` with a low `ARIA_LLM_DAILY_CALLS` (for example
100), or `off` for $0. Use `claude` (the direct Anthropic API) only with a separate Anthropic budget.
Don't run (a) or (b) on the credit.

#### Setting up option (e)

1. The deployment already exists: model `gpt-4.1-mini`, deployment name `aria-chat`, type GlobalStandard,
   in your Foundry resource (below, `<resource>` in resource group `<resource-group>`). Its endpoint
   (not a secret) is `https://<resource>.openai.azure.com/`.
2. Get a key. **You run this yourself**; never paste the key into the repo, a commit, an issue, a chat or
   a log:
   ```bash
   az cognitiveservices account keys list -g <resource-group> -n <resource>
   ```
   It prints `key1` and `key2`; use one, keep the other for rotation
   (`az cognitiveservices account keys regenerate ... --key-name key2`).
3. Set the configuration. Locally, in the git-ignored `.env` (placeholders in `.env.example`):
   `ARIA_LLM_PROVIDER=azure`, `ARIA_AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com/`,
   `ARIA_AZURE_OPENAI_API_KEY=<key>` (`docker compose` passes them to the `django` service). In production,
   store the key as a platform secret (section 5) and set the other values as plain variables.
4. Start the app. With `azure` selected, a missing key or an endpoint that is not
   `https://<name>.openai.azure.com/` (or `.cognitiveservices.azure.com`) stops it at startup with an
   `ImproperlyConfigured` message naming the setting (never the key).
5. Check it once: `python manage.py rag_eval --with-model` (inside the container) answers the fixed question
   set through the deployment and reports how many answers cite a source. It is an operator command and
   does not count against the daily cap, so it costs one call per answerable question.

How the provider talks to Azure (`chatbot/providers.py`): `POST {endpoint}/openai/deployments/{deployment}/chat/completions?api-version=2024-10-21`
with the `api-key` header and `stream: true`, over urllib (no new dependency). `max_tokens` is
`ARIA_LLM_MAX_TOKENS`; `gpt-4.1-mini` is not a reasoning model, so it takes `max_tokens` (reasoning
models such as the o-series need `max_completion_tokens` and reject `temperature`; this provider does not
support them). Retries: up to 3 attempts in total, only for throttling (429), server errors (5xx)
and failures while connecting or sending the request. A timeout or dropped connection after the
request was sent is not retried, because Azure may already be generating (and billing) that answer;
a `Retry-After` over 4 seconds fails at once instead of holding the worker. Redirects are never
followed (urllib would re-send the `api-key` header to the new host). The whole answer, retries and
streaming included, must finish within `ARIA_AZURE_OPENAI_DEADLINE_SECONDS` (default 90 s, wall
clock), checked before every read; one read that starts just before it can still wait up to
`ARIA_AZURE_OPENAI_TIMEOUT` (60 s), so deadline + timeout must stay below
`ARIA_CHAT_STREAM_LOCK_SECONDS` (180) and a stalled or trickling stream frees its gunicorn thread and
the account's stream lock in time. Every failure becomes the normal
"could not complete the response" message; an answer whose finish reason already arrived is kept
even if the connection drops before the closing `[DONE]`. A `content_filter` stop from Azure's
content filter is treated as a failure too: the page replaces any text already shown with that
message, and Ask Aria's AI wording discards it. Keep the deployment on Azure's default (synchronous)
content filtering, not asynchronous filtering, so the text that streams out has been filtered.

### The app's own daily cap: `ARIA_LLM_DAILY_CALLS`

Every chat-model call counts against one site-wide number per **UTC day** (default 300): policy
answers and the optional "Explain this answer with AI" wording. The count is kept in the shared cache, so it
holds across gunicorn processes and replicas. Each call claims a numbered slot with an atomic
`cache.add`, so two replicas can't both take the last call (`chatbot/budget.py`). Two caveats:

- The cap is only site-wide with a **shared** cache. The production default is `DatabaseCache`;
  `ARIA_CACHE_BACKEND=locmem` without `DJANGO_DEBUG` makes it a cap per gunicorn process (and per
  replica), so the real limit is the cap times the number of processes.
- `DatabaseCache` culls a third of its rows when the table passes `MAX_ENTRIES`, and a culled slot key
  can be claimed again. On a busy cache the day's total can then go somewhat over the cap. Watch the
  provider's usage (Azure OpenAI metrics or the Anthropic usage page) rather than treating the cap as exact.

At the cap:

- Policy questions return the cited source excerpts without model wording. The note reads "AI
  answers are paused for today — here are the policy sections."
- Catalogue answers keep working. The "Explain this answer with AI" button is not offered.
- Nothing is an error, consent is not asked, and the model is not called until 00:00 UTC, which is
  16:00 or 17:00 the previous day in Vancouver.
- The log gets one warning, `daily chat-model cap reached`, when the last call of the day is taken.

What one call can cost, roughly: the instructions plus at most 3 excerpts of ~700 characters plus the
question (at most 1,000 characters) is under ~4,000 characters in (very roughly 1,000 tokens), and at
most `ARIA_LLM_MAX_TOKENS` (350) out (AI wording: at most 220). So 300 calls a day are at most about
300 k input and 105 k output tokens a day. Multiply by the model's current per-token price on
the provider's pricing page; this guide states no price. The cap counts questions sent to the
model, not billed requests: the Claude client retries a failed request up to twice (the SDK's
`max_retries=2`), so in the worst case one counted call is billed up to 3 times; the Azure OpenAI
provider retries only requests Azure rejected (429, 5xx) or that never got through, which should not
be billed (not verified against an Azure bill). `manage.py rag_eval --with-model` is an operator
command and does not count against the cap.

### Weekly spend checklist (10 minutes)

1. **Cost Management → Cost analysis**, current month, grouped by resource: is anything there you
   don't expect? Compare actual and forecast with the $100.
2. **Credit left**: the subscription's credit balance in Cost Management + Billing. Is the burn
   rate on track to last the period?
3. **Container App metrics** (replica count over the week): does it drop to 0 when nobody uses the
   site? If not, find what keeps it awake (probe, monitor, bot traffic in the logs).
4. **Resource list**: `az resource list -g $RG -o table`. Delete anything left over from experiments
   (GPU apps, extra environments, workspaces, old revisions or jobs).
5. **Logs**: how often `daily chat-model cap reached` appeared. Every day means the cap is
   doing its job, or that it is too low for real use.
6. **Model usage**: with `azure`, the Azure OpenAI resource's cost in Cost analysis and its
   token metrics (resource → **Monitoring → Metrics**); with `claude`, the usage page in the Claude
   Console against your own limit (not on the Azure bill).
7. **Neon**: compute hours used against the free plan's allowance (section 2). If it never sleeps,
   find what keeps querying it.

### Database: Neon free plan (not Azure credit)

The database is Neon Postgres (section 2), billed by Neon and not by Azure, so it uses none of the
Azure credit. The free plan is enough for a demo if the database can sleep. Its limits are in section 2;
the main thing that breaks them is something querying the database around the clock (health checks,
monitors, scheduled jobs).

### Scheduled jobs on a demo

Neon suspends an idle compute: "When your database is inactive, it automatically scales to zero
after 5 minutes", and on the Free plan "this setting is fixed"; the next query wakes it again
([Neon: Scale to zero](https://neon.com/docs/introduction/scale-to-zero), checked 2026-12-07). You pay
only for the time the compute is awake, which on the Free plan comes out of the monthly CU-hours in
section 2. So every scheduled job run wakes the database for at least those 5 minutes, and every
Container Apps job run also costs its own start-up (image start plus Django import) out of the
vCPU-second grant. The section 4 schedule is sized for real traffic. On the $100 demo:

- Run `sweep_pending_payments --older-than 30m` **hourly** (or every few hours), not every 15 minutes.
  A job every 15 minutes keeps Neon awake at least a third of the time before any visitor arrives.
  Stuck orders just wait a little longer to be closed; nothing else depends on it.
- **Skip** the hourly `aria_cache` cleanup. `DatabaseCache` culls by itself when the table fills up.
- Run the **daily** jobs back to back in one job, so the database wakes once a day for them:
  `sh -c "python manage.py refresh_analytics_rollups && python manage.py clearsessions"`.
- Count the job runs in both budgets: Neon compute hours (weekly checklist item 7) and Container Apps
  vCPU-seconds (item 3).

## 9. Known gaps before real customers

- A real payment gateway (Stripe) replaces FakeGateway, after which `ARIA_ALLOW_FAKE_GATEWAY` is never set
  (`docs/follow-ups.md`).
- A real email provider (`ARIA_EMAIL_BACKEND=smtp`).
- Chat transcript retention (90 days, then anonymised) and the chat provider's own data retention
  (Claude API or Azure OpenAI) must be configured and verified before the privacy notice claims them.
- Index migrations on large tables: every new index on `orders`/`order_items`-sized tables must use
  `AddIndexConcurrently` (non-atomic migration, as the existing index migrations do) and run through
  the direct host.
