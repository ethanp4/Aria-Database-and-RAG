# Deploying Aria (Neon Postgres + a container host)

Nothing in this guide has been created in any cloud account yet. It describes the intended setup:

```
browser ──HTTPS──> platform proxy (TLS) ──HTTP──> Django container (gunicorn + WhiteNoise)
                                                     ├── Neon Postgres (+ pgvector), pooled connection
                                                     ├── Claude API (chat answers)
                                                     └── fastembed, in-process (question embeddings)
```

- **Database:** [Neon](https://neon.com) serverless Postgres with pgvector. It holds the app tables, the
  RAG index (`rag_document_chunks`, `rag_index_meta`) and the shared cache table (`aria_cache`).
- **App:** the repo's `Dockerfile` image. It is provider-agnostic. Below are the steps for **Azure Container
  Apps** (CLAUDE.md "Azure later") and **Render** (the cheap alternative).
- **Models:** no model server in production. `ARIA_LLM_PROVIDER=claude`, `ARIA_EMBED_PROVIDER=fastembed`
  (see `rag/README.md` "Providers").

ALL DATA IS SYNTHETIC. Never load real personal data into any of these environments.

## 1. What the image does

| Piece | Where | Notes |
|---|---|---|
| Web server | `gunicorn` (`aria_project/gunicorn.conf.py`) | `gthread` workers: 2 processes × 4 threads by default (`WEB_CONCURRENCY`, `GUNICORN_THREADS`). Threads matter because a chat answer streams for up to a minute. Binds `0.0.0.0:$PORT` (default 8000). |
| Static files | WhiteNoise, `collectstatic` at **build** time | Hashed file names, gzip/brotli copies, `Cache-Control: immutable`. No bucket or CDN needed at this scale. |
| Startup | `python manage.py warm_models && exec gunicorn ...` | `warm_models` downloads and test-loads the fastembed model before gunicorn starts (in its own process: each worker still loads it from disk on its first chat question). It only warns on failure, so the shop still starts; the chatbot answers 503 until the model loads. |
| User | `aria` (uid 1000), not root | |
| Health | `GET /healthz` | `SELECT 1` on the database: `200 {"status":"ok"}` or `503`. No auth. It answers before host validation and the HTTPS redirect, so probes can call the container by IP over HTTP. With `ARIA_HEALTHZ_TOKEN` set, only a request sending it in the `X-Aria-Healthz-Token` header gets the database check; anyone else gets `200 {"status":"ok"}` and the database is not touched. |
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
  `AddIndexConcurrently` migrations (accounts 0007, orders 0005/0006, products 0006, refunds 0004)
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
| `ANTHROPIC_API_KEY` | **yes** | Claude API key (read from the environment only; chatbot/providers.py) |
| `EMAIL_HOST_PASSWORD` | **yes** | SMTP relay password (if `ARIA_EMAIL_BACKEND=smtp`) |
| `DJANGO_ALLOWED_HOSTS` | no | the site's host names, comma-separated (e.g. `aria.example.com,aria-web.onrender.com`) |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | no | the same hosts with scheme: `https://aria.example.com` |
| `ARIA_TRUSTED_PROXY_HOPS` | no | `1` on Azure Container Apps and Render (see below) |
| `ARIA_TRUSTED_PROXY_CIDRS` | no | optional: the proxy's address range, if the platform documents one (comma-separated; a malformed value stops the app at startup) |
| `ARIA_CACHE_MAX_ENTRIES` | no | rows the `DatabaseCache` table may hold before Django culls a third (default 100000; see "Rate limits") |
| `ARIA_LLM_PROVIDER` / `ARIA_EMBED_PROVIDER` | no | `claude` / `fastembed` |
| `ARIA_CLAUDE_MODEL` | no | default `claude-haiku-5-5` |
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
```

- **Scheduled jobs** (Container Apps scheduled jobs, Render Cron Jobs or cron; all with the direct
  connection string):

  | When | Command | Why |
  |---|---|---|
  | daily, after midnight site time | `python manage.py refresh_analytics_rollups` | analytics rollups + warm tab caches (below) |
  | every 15 minutes | `python manage.py sweep_pending_payments --older-than 30m` | closes orders stuck in `PENDING_PAYMENT` (a crash or lost request mid-checkout): voids any authorization it finds, marks the order `PAYMENT_FAILED` and writes an `order_events` row. Never touches confirmed orders, skips rows a running checkout holds, idempotent (`orders/sweep.py`). A void the gateway does not confirm leaves the payment `VOID_FAILED` on the admin **Payment follow-ups** page (`/staff/payments/follow-ups/`). `--dry-run` lists without changing anything |
  | daily | `python manage.py clearsessions` | Django never deletes expired sessions by itself; the `django_session` table grows with every visitor |
  | hourly | `python manage.py shell -c "from django.db import connection; from django.utils import timezone; connection.cursor().execute('DELETE FROM aria_cache WHERE expires < %s', [timezone.now()])"` | optional: `DatabaseCache` deletes an expired row only when that key is read again or when a write finds the table over `MAX_ENTRIES` (it then removes expired rows first, and a third of the live ones if still over). Rate-limit buckets are never read again once their window has passed, so they pile up until a cull; this removes them early. Keys with no timeout (sign-in generations) never expire and stay |

- Schedule `python manage.py refresh_analytics_rollups` **daily** shortly after midnight site time,
  with the direct connection string (Container Apps scheduled job, Render Cron Job or cron; commands in
  docs/performance-and-scale.md, "Scheduling the rollups"). If it stops running, analytics stays
  correct but long-range tabs get slower. It also warms the admin analytics caches for the default
  filters afterwards, so give the job a timeout of several minutes at full scale.
- **Index migrations run `CREATE INDEX CONCURRENTLY`** (non-atomic migrations: accounts 0007, orders
  0005, 0006 and 0007, products 0006, refunds 0004, analytics 0003). They don't block writes, but if one is interrupted (timeout,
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
  --cpu 1.0 --memory 2.0Gi --min-replicas 0 --max-replicas 3 \
  --secrets django-secret=<...> database-url=<pooled url> anthropic-key=<...> \
  --env-vars DJANGO_SECRET_KEY=secretref:django-secret DATABASE_URL=secretref:database-url \
    ANTHROPIC_API_KEY=secretref:anthropic-key ARIA_LLM_PROVIDER=claude ARIA_EMBED_PROVIDER=fastembed \
    ARIA_TRUSTED_PROXY_HOPS=1 DJANGO_ALLOWED_HOSTS=<app>.<env-id>.<region>.azurecontainerapps.io \
    DJANGO_CSRF_TRUSTED_ORIGINS=https://<app>.<env-id>.<region>.azurecontainerapps.io \
    ARIA_ALLOW_FAKE_GATEWAY=true
```

- **Direct connection secret:** the release job and the scheduled jobs below use the **direct**
  (non-pooled) Neon string. Store it once as its own secret:
  `az containerapp secret set -g $RG -n $APP --secrets database-url-direct=<direct url>` and, for each
  job, `--secrets database-url-direct=<direct url>` on `az containerapp job create` (jobs have their own
  secrets), then `--env-vars DATABASE_URL=secretref:database-url-direct`.
- **Release job:** create a manual Container Apps **job** from the same image with
  `DATABASE_URL=secretref:database-url-direct` and command
  `sh -c "python manage.py migrate --noinput && python manage.py createcachetable"`. Start it
  (`az containerapp job start`) before switching traffic to the new revision. Add the ingest command
  when documents changed.
- **Probes:** set a **startup** probe (and optionally a readiness probe) on HTTP `/healthz`, port 8000,
  and keep the **liveness** probe on TCP 8000. Every `/healthz` call wakes Neon, so a 10-second liveness
  probe would keep the database awake around the clock and use up the free compute.
- **Revisions:** single revision mode. A new image creates a new revision. Roll back by reactivating the
  previous revision. Migrations must stay backward compatible for one release, so the old revision keeps
  working against the new schema.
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
5. **Pre-deploy command** (paid instance types):
   `sh -c "python manage.py migrate --noinput && python manage.py createcachetable"`, with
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
| Email | provider-dependent | Needed before real customers: order confirmations and guest order links. |

The biggest hidden cost is **keeping things awake**. Health probes, uptime monitors and
`--min-replicas 1` keep both the container and Neon compute billing. For a portfolio demo, accept
cold starts. For real traffic (the 1M transactions/month target), expect an always-on app replica and a
paid Neon plan.

## 8. Known gaps before real customers

- A real payment gateway (Stripe) replaces FakeGateway, after which `ARIA_ALLOW_FAKE_GATEWAY` is never set
  (`docs/follow-ups.md`).
- A real email provider (`ARIA_EMAIL_BACKEND=smtp`).
- Chat transcript retention (90 days, then anonymised) and the Claude API's own data retention must be
  configured and verified before the privacy notice claims them.
- Index migrations on large tables: every new index on `orders`/`order_items`-sized tables must use
  `AddIndexConcurrently` (non-atomic migration, as the existing index migrations do) and run through
  the direct host.
