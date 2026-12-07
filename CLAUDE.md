# Aria: E-commerce Platform + RAG Chatbot

Full-stack e-commerce app (diving/watersports gear) with a customer storefront,
staff order/refund screens, an admin analytics dashboard, and a RAG chatbot.
ALL DATA IS SYNTHETIC. Never add real personal data to the repo, fixtures, or logs.

## Stack
- Web: Django 6.1 monolith, server-rendered templates + Bootstrap
  (`aria_project/templates/base.html`, per-app `templates/<app>/`). No separate API framework.
- DB: PostgreSQL 18 + pgvector via `django-environ`; settings read `DB_NAME`, `DB_USER`,
  `DB_PASSWORD`, `DB_HOST`, `DB_PORT` (or one `DATABASE_URL`, used for Neon in production) from the
  environment or the `.env` file in the repo root (template: `.env.example`). ACID matters here.
- RAG chatbot (built): pgvector + full-text hybrid retrieval over `rag/documents/`; providers in
  `chatbot/providers.py`: chat = Azure OpenAI `gpt-4.1-mini` (`azure`, urllib, no SDK) or Claude API
  (`claude`) in production / Ollama locally (`ARIA_LLM_PROVIDER`),
  embeddings = fastembed in production / Ollama locally (`ARIA_EMBED_PROVIDER`). See `rag/README.md`.
  `ARIA_LLM_PROVIDER=off` answers with cited excerpts only; `ARIA_LLM_DAILY_CALLS` is a site-wide
  daily cap on model calls (`chatbot/budget.py`).
- Analytics (built): Plotly.js charts from JSON built server-side with SQL aggregates (`analytics/`).
  Apache Spark is not used.
- Infra: Docker Compose for development with three services: `db` (`pgvector/pgvector:pg18-trixie`,
  host port `DB_DOCKER_PORT`, default 5433), `ollama` (local models), `django` (runserver,
  `DJANGO_DEBUG=true`). Production: the same image runs gunicorn + WhiteNoise against Neon Postgres,
  on Azure Container Apps or Render (`docs/deploy.md`)
- Scale target: 1,000,000 transactions/month (design queries and indexes for this)

## Project layout (`aria_project/`)
- `aria/`: settings, root urls
- `accounts/`: Account (login), Profile, Address models; register/login/logout/profile and
  address-book views; `permissions.py` (role decorators); context processors that put `profile`, `account_id`, `username` in every template;
  `middleware.py` (back-office idle timeout); `verification.py` (email verification links)
- `products/`: Category, Product, InventoryMovement, Promotion, PriceChange; browse page, admin
  dashboard, product/category create+edit, staff product list; `create_sample_data` management command
- `core/`: home page, contact-staff form (SupportMessage), `ratelimit.py` (cache rate limiter,
  trusted-proxy client IP), `health.py` (`GET /healthz`), `csp_report.py` (CSP violation reports),
  `seed_business` management command
  (12 months of synthetic business data, `docs/seed-data.md`)
- `cart/`: session cart (`cart.py`), cart views, cart-count context processor
- `orders/`: Order, OrderItem, Carrier models; `services.py` (`place_order`, `mark_shipped`),
  `pricing.py` (`quote()`, placeholder tax table), checkout, customer order history, guest order
  link (`links.py`) and lookup, confirmation email (`emails.py`), staff order list/detail/mark shipped;
  OrderEvent (append-only); `sweep.py` + `sweep_pending_payments` command (stuck PENDING_PAYMENT orders)
- `payments/`: Payment model, `gateway.py` (`PaymentGateway` protocol + `FakeGateway`, startup guard
  `ARIA_ALLOW_FAKE_GATEWAY`), `masking.py`, `test_cards.py`; admin Payment follow-ups page (void failures,
  declined/unknown refund payouts) and retry void
- `refunds/`: Refund, RefundItem, RefundEvent (append-only), DuplicateRefundFlag; customer refund
  request/detail/cancel, staff queue/detail/approve/decline/complete, admin resolution of a declined
  payout (retry as a new attempt, or "refunded outside Aria"); `services.py`
- `console/`: back-office home and staff list of support messages (staff + admin)
- `analytics/`: admin business tabs (CSV export, Create sale, Set price) and staff refund workload
- `chat/`: the Ask Aria page (renders only; the browser calls `assistant` and `chatbot`)
- `assistant/`: Ask Aria shopping assistant API (catalogue facts: size, stock, price,
  compatibility; customer's own order status); rule-based, read-only, rate limited
- `chatbot/`: RAG policy chatbot API (`/api/chat/stream/`, SSE), retrieval, providers, consent,
  migration for the pgvector tables, `rag_eval` and `warm_models` management commands
- Payments and tax are TEMPORARY (FakeGateway, placeholder tax table); see docs/follow-ups.md

## Auth (custom, not django.contrib.auth)
- Login checks `Account.password_hash` (Django hashers) and stores `account_id` and
  `username` in the session. Read the current user from `request.session['account_id']`.
- Role lives in `Account.account_type`: `'user'` (customer), `'staff'`, `'admin'`
  (constants `ROLE_CUSTOMER`, `ROLE_STAFF`, `ROLE_ADMIN` in `accounts/models.py`).
- Gate every view with `accounts/permissions.py`: `@login_required` or
  `@role_required(ROLE_STAFF, ROLE_ADMIN)`; get the user with `current_account(request)`.
  Not logged in → login redirect; wrong role → 403; another customer's object → 404
  (filter the lookup by `account=current_account(request)`).
- Public storefront views (product detail, cart, checkout) use `@customer_or_guest`:
  guests and customers pass, staff/admin get 403.
- `/admin/` is the stock Django admin and uses a separate user system; don't rely on it
  for app roles.

## Commands (run from `aria_project/` unless noted)
- Start stack (repo root): `docker compose up --build` (starts `db`, `ollama` and `django`)
- Run locally: `python manage.py runserver` (`.env` needs `DJANGO_DEBUG=true` and
  `ARIA_ALLOW_FAKE_GATEWAY=true`, as in `.env.example`)
- Tests: `python manage.py test`  (run before every commit)
  Django 6.1 needs Python >= 3.12. If the host Python is older, run in the compose image
  (repo root, Git Bash, with `docker compose up -d db`):
  `MSYS_NO_PATHCONV=1 docker compose run --rm --no-deps -v "$(pwd -W)/aria_project:/app" django python manage.py test`
- Migrations: `python manage.py makemigrations` / `python manage.py migrate`
- Sample data: `python manage.py create_sample_data --password <pw> --staff-password <staff pw>`; default logins:
  `create_default_accounts`; full business scenario: `seed_business` (`docs/seed-data.md`)
- RAG index: `python rag/ingest_documents.py` (repo root); retrieval eval: `python manage.py rag_eval`
  (`rag/README.md`)
- Analytics rollups: `python manage.py refresh_analytics_rollups` (daily job; `docs/deploy.md`)
- Stuck checkouts: `python manage.py sweep_pending_payments --older-than 30m` (scheduled job; `docs/deploy.md`)
- Unlock a sign-in lockout: `python manage.py clear_login_limits --username <u>` (or `--ip`, `--all`)
- Deploy: `docs/deploy.md` (Neon, Azure Container Apps / Render, release steps)
- Lint (repo root): `ruff check .` (config `ruff.toml`; dev tools in `requirements-dev.txt`).
  No formatter enforced. CI (`.github/workflows/ci.yml`) runs lint, tests with coverage,
  pip-audit/bandit and a Docker build; see `docs/ci-cd.md`.

## Database
- Django models + migrations are the source of truth. Schema changes go through
  migrations only. Never edit the DB by hand.
- `docs/schema.sql`, `docs/sample-data.sql` are Phase 1 design artifacts. `schema.sql` does not
  run as-is and does not match the models; use it only as a reference.
- Implemented tables: `accounts`, `profiles`, `addresses`, `categories`, `products`,
  `inventory_movements`, `promotions`, `price_changes`, `carriers`, `orders`, `order_items`,
  `payments`, `order_events`, `refunds`, `refund_items`, `refund_events`, `duplicate_refund_flags`,
  `support_messages`; RAG index `rag_document_chunks` + `rag_index_meta` (raw SQL in
  `chatbot/migrations/0001`, rows written only by `rag/ingest_documents.py`); cache table
  `aria_cache` (production, `createcachetable`); analytics rollups `analytics_daily_orders`,
  `analytics_daily_products`, `analytics_daily_shipping`, `analytics_daily_customers`,
  `analytics_daily_status`, `analytics_rollup_state` (written only by `refresh_analytics_rollups`).
- Policy documents are Markdown files in `rag/documents/{shared,customer,support}/`, indexed into
  `rag_document_chunks` (no `policy_documents` table). `accounts_receivable` / `accounts_payable`
  from the Phase 1 design are not built (an accounting system is out of scope).
- Stock changes must write an `InventoryMovement` in the same transaction
  (see `products/views.py` `product_edit_view`, which locks the row and rejects stale
  edits, and `orders/services.py` `place_order`).

## Roles and permissions (enforce SERVER-SIDE in every view, never only in the UI)
- Customer (`account_type='user'`): order, request refunds, see ONLY their own history.
  Cannot approve refunds, edit products, or see analytics.
- Staff (`account_type='staff'`): view all orders, approve refunds, use chatbot.
  Payment details are masked. Cannot edit products or see analytics.
- Admin (`account_type='admin'`): analytics, edit products, oversee refunds
  (incl. duplicate-refund flags).
- Guest (not logged in): browse, cart, checkout, and view their own order via the private
  order link or email+order-number lookup. No account pages.
- Shipper: does not sign in, no screen. Do not build one.

## Critical invariants (do not break; add tests when touching these)
1. An order must NEVER show "Confirmed" unless payment succeeded.
   Payment failure or timeout leaves the order unconfirmed.
2. Stock can hit zero before checkout commits. Check and decrement stock
   inside the same transaction that confirms the order (`transaction.atomic()` +
   `select_for_update()`). Handle the failure gracefully (clear message, no charge).
3. Refunds must be idempotent. Disabling the button on first click is only the
   UI layer. The server must also reject duplicates (idempotency key and/or unique
   constraint) and flag duplicate attempts for admin review.
4. Placing an order happens exactly once per checkout (guard against retries
   and double submits).
5. Chatbot cannot execute or cancel anything. It explains and informs only;
   a human confirms any action. It must have no write access to orders/refunds.
6. If the chatbot finds no relevant source, it must REFUSE and offer a human.
   It must not guess. Keep this behavior covered by tests.

## Sensitive data rules
- Payment method: store token + last 4 digits ONLY. Never a full card number,
  never in logs, prompts, fixtures, or chatbot context.
- Fraud/refund-risk score: visible to staff and admin/finance only.
  Never expose to customers or send into customer-facing chatbot answers.
- Retention: customer data = while account active + 2 years;
  order/payment status = 7 years; chat transcripts = 90 days, then anonymized;
  product catalogue is public.
- Customers must never see another customer's data (test this on every new view).

## RAG chatbot
- Sources: the policy documents in `rag/documents/` (32 today) + order records.
- Order records must be access-scoped to the asking user's role/identity.
- Answers should cite the policy source used.
- Changes to prompts, retrieval, or chunking need a before/after check on a
  fixed set of test questions, including out-of-scope questions that must be refused.

## Scope
- In scope: chatbot, admin analytics dashboard, staff order/refund handling,
  customer payment workflow.
- Out of scope (don't build or suggest): recommendations, tech support,
  predictive analytics/ML, logistics, accounting, crypto, financing,
  international tax, multicurrency, wish lists.
  (The CAD/USD `currency` columns are left over from the Phase 1 design; don't build
  conversion or multicurrency features on them.)
- Deferred: loyalty points, marketing-consent preferences.

## Working agreements
- Before changing code, read the relevant existing modules and follow their patterns.
  Explain the plan first for anything touching orders, payments, refunds, or permissions.
- Never commit secrets (.env, Azure keys, Anthropic API key).
- Git: work on a feature branch, small commits with clear messages, never push to master.
  Open a PR rather than merging directly.
- Don't add dependencies without saying why (`requirements.txt` is UTF-16 encoded;
  keep the encoding when editing it).
