# Performance and scale

How Aria was load and stress tested against the target of **1,000,000 transactions per month**, what
was slow, what was changed, and how to size production. All measurements were taken on one laptop
(below) against the full synthetic seed (`seed_business`, docs/seed-data.md). ALL DATA IS SYNTHETIC.

**Short version.** In the earlier tuning round (before the hardening changes), one 2-vCPU app container
with the default 2 gunicorn processes x 4 threads served
the expected peak (about 4 checkouts/s plus 20x that in browsing, ~109 HTTP requests/s) for 5 minutes at
p50 190 ms / p95 480 ms with no errors, using about 0.2 of a CPU core on Postgres. Before this work
the same container could not keep up (84 req/s served, p50 1.4 s, p95 2.4 s). The app tier, not the
database, is the limit: it is CPU bound on Django template rendering. For production: 2 replicas of
2 vCPU (autoscale to 4) and Neon autoscaling 1-4 CU, with the daily analytics rollup job scheduled.
The later step-up stress (2026-12-07, code with all hardening changes) put one replica's breaking point at
~110-115 req/s, i.e. right at peak: plan on two replicas for peak, not one (section 6). The 10-minute soak
found that gunicorn worker recycling piled all keep-alive connections onto one worker; recycling is now
off by default. Details and caveats below.

## 1. Target in numbers

| | Average | Peak (x10) |
|---|---|---|
| Transactions (checkouts) | 1,000,000 / month = 0.39/s | ~4/s sustained |
| Storefront pages (~20x checkouts) | ~8/s | ~80/s |
| HTTP requests in the load mix | ~10/s | ~102-109/s |
| Orders stored | 12M / year | |

Today the business does ~10,000 orders/month, so the target is 100x current volume.

## 2. Environment and method

**Hardware (one laptop; everything ran on it at once).** Intel Core i7-12700H (14 cores: 6 performance +
8 efficiency, 20 threads), 15.7 GB RAM, NVMe SSD (Micron 2450), Windows 11 with Docker Desktop on WSL2
(Docker sees 20 CPUs and 7.6 GB). Postgres 18 + pgvector (`pgvector/pgvector:pg18-trixie`) with stock
settings: `shared_buffers` 128 MB, `work_mem` 4 MB, `max_connections` 100.

**Data.** A copy of the seed database (`CREATE DATABASE aria_load TEMPLATE aria_seed`), reset between
the main runs: 60k customers, 350 staff, 149 products, 120k orders over 12 months (211k order lines,
120k payments, 210k inventory movements), 4.9k refunds. 257 MB on disk. The test writes real orders
into the copy, never into the demo dataset.

**System under test.** The production image and settings: gunicorn (`gunicorn.conf.py`, gthread),
`DJANGO_DEBUG=false`, `DatabaseCache`, WhiteNoise static files, `ARIA_ALLOW_FAKE_GATEWAY=true` (test
cards), `ARIA_HTTPS=false` because the test speaks plain HTTP on localhost. The container is capped at
**2 CPUs and 3 GB** (`docker run --cpus 2`) to model one production replica. Database on the same
Docker network. How to reproduce: `loadtest/README.md`.

**Load generator.** Locust 2.46 on the host (not in the app image), `loadtest/locustfile.py`.
User classes and their pace (constant throughput, so N users give a fixed request rate):

| Class | Weight | Pace | Does |
|---|---|---|---|
| Browser | 80 | 1 page/s | home, category, search (incl. a no-match search), product |
| Buyer | 40 | 1 checkout / 10 s | product, add to cart, checkout page, review (`action=update`), place order with the approving test card |
| Customer | 10 | 1 page / 2 s | sign in once, order history, order detail, browse |
| Staff | 8 | 1 page / 3 s | sign in once, refund queue (filters, risk sort, search, page 2), refund detail, staff order list + search + detail, console |
| Admin | 2 | 1 page / 10 s | sign in once, analytics tabs and periods (mostly the cached default) |

140 users = ~4 checkouts/s + ~80 storefront pages/s = the peak above. Rate limits stay at their
production values: only failed sign-ins count, and the test signs in correctly.

**Monitoring.** `docker stats` for the app and database containers and `pg_stat_activity` (connections,
active queries), sampled every 2 s. EXPLAIN (ANALYZE, BUFFERS) for queries, cProfile for the app tier.

**Runs.** (a) baseline: 140 users for 5 minutes; (b) step-up stress: `loadtest/stepload.py` starts at 70
users and adds 35 users (~1 checkout/s) every 60 s until the rolling p95 passes 2 s or a step's error
rate passes 1 %; (c) soak: 140 users for 10 minutes ((b) and (c) ran in the 2026-12-07 sweep, section 6). Tuning
comparisons ran 2 minutes each.

## 3. Database: query plans and indexes

EXPLAIN (ANALYZE, BUFFERS) of every query each hot page runs, on the 120k-order copy, warm cache. Times
are the sum of the plans' execution times over the page's queries. EXPLAIN ANALYZE times every plan node,
which adds overhead on big aggregates, so these run higher than the same queries in a normal request
(compare section 4, which measures wall-clock time).

| Page | Before | After | Change |
|---|---|---|---|
| Home, browse (category / search), product, cart | 0.2-25 ms | same | already indexed; the home page's 25 ms is the popular-products query, cached 30 min |
| Customer order history / detail | 1.4 / 0.5 ms | same | |
| Staff order list (page 1 / page 10) | 2.8 / 7.0 ms | same; any depth 0.04 ms | keyset paging (Task 15): a page 60,000 orders deep is one index range scan, no OFFSET; the capped count runs on the first page only |
| Staff order search by customer name | 290 ms | 15 ms | trigram indexes, conditions on `orders` itself (below) |
| Staff order search by email | 632 ms | 0.9 ms | |
| Staff order search, no match | 609 ms | 0.7 ms | |
| Refund queue (page 1 / page 5) | 3.2 / 4.5 ms | same | |
| Refund queue sorted by risk | 40-375 ms (parallel seq scan of orders) | 0.5 ms | sort indexes |
| Refund queue search / no match | 97 / 94 ms | 13 / 4 ms | indexed subqueries instead of joins |
| Admin dashboard | 172 ms | 117 ms | inventory movements newest-first index |
| Analytics overview, cold (QTD / YTD / 12 months) | 1,049 / 1,439 / 1,732 ms | 57 / 195 / 221 ms | daily rollups (section 4) |
| Analytics sales, cold (YTD / 12 months) | 2,099 / 1,835 ms | 146 / 135 ms | rollups; the 12-month product query spilled a 25 MB sort to disk |
| Analytics products / refunds, cold (12 months) | 188 / 68 ms | 35 / 20 ms | |
| Analytics pricing, cold (12 months) | 224 ms | 173 ms | |
| Analytics operations, cold (YTD / 12 months) | 781 / 986 ms | 79 / 95 ms (Task 15, wall clock of the builder) | shipping histograms rollup, `idx_orders_delivered` (section 4) |
| Policy chatbot retrieval (pgvector + full text) | 11-30 ms end to end, 2-3 ms SQL | | 82 chunks; no ANN index needed yet |

**Indexes added** (all in migrations; the big tables with `AddIndexConcurrently` in non-atomic
migrations so they don't lock writes; `pg_trgm` via `TrigramExtension`, `IF NOT EXISTS`):

| Index | Size at 120k orders | For |
|---|---|---|
| `idx_orders_email_trgm`, `idx_orders_name_trgm` (GIN trigram on `UPPER(contact_email / contact_name)`) | 9.7 / 5.1 MB | staff order search (`icontains` compiles to `UPPER(..) LIKE UPPER(..)`, so the index is on `UPPER`) |
| `idx_profiles_first_trgm`, `_last_trgm`, `_email_trgm` | 1.0 / 1.2 / 4.3 MB | refund queue and staff search by customer name/email |
| `idx_refunds_risk_sort` (risk desc, created, id), `idx_refunds_amount_sort` | 0.2 MB | refund queue sorts |
| `idx_refunds_open_risk` (partial, `WHERE status = 'requested'`) | 16 kB | the open queue sorted by risk |
| `idx_inv_movements_created` | 6.5 MB | admin dashboard "recent stock changes" |

**Dropped:** `idx_order_items_product` had 0 scans in `pg_stat_user_indexes` after all runs; the
`(product, -order)` index covers every product lookup.

**Search rewrite.** The staff order search was one `OR` across `orders`, `accounts` and `profiles`
joins, which Postgres can only answer by reading every order. It now matches the order's own contact
name/email (trigram index) or an account id list resolved first from username / profile name (capped at
2,000 accounts, above which it falls back to a subquery). The refund queue search uses indexed
subqueries the same way. Both query shapes are covered by tests.

**N+1 check.** Every list page has an `assertNumQueries` test; none grew with rows. One per-request
query was removed: the profile context processor no longer queries for guests (0 queries without a
session, 1 when signed in).

## 4. Analytics at scale: daily rollups

The analytics tabs are cached for 10 minutes, but a cache miss (first view of a period, any filter
change) aggregated every order line in range. At 120k orders the 12-month sales tab took ~2 s; the
work grows with order count, so at 1M orders/month (12M rows a year) the same query would take on
the order of **3 minutes** (100x, before any spill-to-disk penalty). The brief's threshold was 2 s.

`analytics_daily_orders` (day x ship country x region: paid orders, revenue, collected, declined,
out-of-stock attempts) and `analytics_daily_products` (day x ship country x product: units, revenue)
hold one row per combination per day. They grow with days x regions x products, **not with orders**:
16,935 + 79,537 rows (2.4 + 11 MB) for 12 months, and about the same at 100x the orders. Long-range
tab queries read whole days from the rollups; today, partial days at the range edges, and any day the
rollups don't cover are read raw, so a missed refresh makes a tab slower, never wrong, with one
exception: the Operations pipeline counts for orders placed more than 3 days ago are a status
snapshot and stay frozen at the last refresh (the tab shows when; docs/deploy.md section 4). Cold tab builds
at 120k orders, measured differently from section 3: wall-clock time of the whole admin page request
in Django's test client (all queries without EXPLAIN instrumentation, Python and template rendering),
analytics cache cleared before each request, best of 2:

| Tab, 12 months | Raw | Rollups |
|---|---|---|
| Overview | 330 ms | 147 ms |
| Sales | 310 ms | 139 ms |
| Products | 126 ms | 55 ms |
| Pricing | 156 ms | 169 ms |
| Refunds | 104 ms | 47 ms |

(The "raw" column already includes the query rewrite that stopped the 25 MB sort spill; the original
code took 1.7-2.1 s for overview/sales.) With rollups the order-count-dependent part of these tabs is
gone except the customer counts (below and section 9).

**Operations and customer counts (Task 15).** Two more tables, built by the same refresh:

- `analytics_daily_shipping`: day x ship country x carrier x whole hours. `shipped` counts orders shipped
  that day by payment-to-shipping time, `delivered` counts orders delivered that day by transit time.
  Both are final once the day is over (an order ships once, is delivered once). Medians, on-time share
  and the time buckets are computed from these hourly histograms, on both the rollup and the raw path:
  a median is interpolated inside the hour holding the middle order (so one order shipped after exactly
  10 h reads 10.5 h), and an order is late at `ANALYTICS_SHIP_TARGET_HOURS` (48) hours or more. Carrier
  deliveries and transit times now count orders delivered in the period. Rows grow with days x carriers x
  hours, not orders: 154,755 rows (15 MB) for 12 months at 120k orders, at most ~4x that at 100x.
- `analytics_daily_customers`: one row per signed-in customer per day (paid orders, sign-up time). Active,
  new and repeat customers stay exact: the rollup rows of whole days and the raw rows of today are
  unioned and grouped per customer in one query. 94,774 rows (12 MB) at 120k orders: the rows are
  narrow, so a 12-month count reads about a tenth of the bytes, but the row count grows with
  customer-days (section 9).
- `analytics_daily_status`: orders per created day x ship country x status, a snapshot as of the last
  refresh. Statuses keep moving after the day is over, and in production a shipped order stays SHIPPED
  (nothing records delivery), so counting the "moving" statuses live would read most of the period's
  orders. Every refresh re-counts the last 90 days (`STATUS_RECHECK_DAYS`; refunds come within the
  30-day return window after delivery), and the pipeline reads the last 3 days (`STATUS_LIVE_DAYS`) live.
  **Staleness bound:** orders placed in the last 3 days are exact; older ones are as of the last refresh
  (at most a day old with the daily job); a status change on an order older than 90 days shows only
  after `--rebuild`. On a SHIPPED-dominant copy of the seed (every DELIVERED set to SHIPPED) the
  pipeline counts take 2.7 ms (12 months) against 164 ms raw; the earlier live-count design read
  116k index entries (38 ms here, about 4 s at 12M orders).

Builder wall clock on a copy of the 120k-order seed, warm database cache, best of 3 (raw path vs rollups):

| 12 months (YTD) | Raw | Rollups |
|---|---|---|
| Operations | 259 ms (248) | 95 ms (79) |
| Customer counts | 68 ms (70) | 40 ms (35) |
| Overview (incl. customer counts) | 267 ms (242) | 111 ms (113) |

The daily 3-day refresh (all tables, statuses re-counted for 90 days) took 3.6 s at 120k orders
including Django start-up. Migrations analytics 0002 and 0003 forget the covered range, so every tab
reads raw until the next `refresh_analytics_rollups` (which then rebuilds everything): run it once after
deploying (docs/deploy.md, section 4).

**Comparisons (B-M1).** A period that ends now is compared with the window the same number of days (or a
year) earlier, ending at the same wall-clock time of day, so both cover the same elapsed time; the scope
line says "up to the same time of day". Custom ranges are whole days and compare with whole days. The
comparison and last-year windows can overlap (YTD from mid-year; 12 months when a Feb 29 is within two
years, where "365 days back" and "a year back" differ by a day), so each window's per-day figures are
aggregated separately (filtered sums in one query per source).

Tests (`analytics/test_rollups.py`) build every tab and query both ways on a fixture with orders across
80 days, both countries, every status and orders at day boundaries, and require identical results;
they also cover refresh idempotency, a late change being picked up, stale and partial coverage, and
the never-built case. A deliberate bug (rolling up today) makes them fail.

### Scheduling the rollups

`python manage.py refresh_analytics_rollups` recomputes the last 3 complete days plus any gap since the
last run, in one transaction (3.6 s at 120k orders, including the 90-day status re-count; see above). `--rebuild` recomputes everything (~10 s at 120k
orders; minutes at 12M, so run it once at the first deploy and after a restore). Run it daily shortly
after midnight site time, against the **direct** (non-pooled) Neon host like migrations:

- **Azure Container Apps:** a scheduled job from the same image,
  `az containerapp job create -g $RG -n aria-rollups --environment $ENV --trigger-type Schedule
  --cron-expression "15 5 * * *" --image <image> --command "python" --args "manage.py"
  "refresh_analytics_rollups" --env-vars DATABASE_URL=secretref:database-url-direct ...`
  (cron is UTC: `15 5 * * *` is 00:15 in Toronto in winter; a few minutes either way doesn't matter
  because the refresh covers 3 days).
- **Render:** a Cron Job service with the same image and command.
- **Any host:** `15 0 * * * cd /app && python manage.py refresh_analytics_rollups`.

After the refresh the command warms the admin analytics caches for the default filters (section 9):
the run takes as long as building those tabs cold (seconds at 120k orders; at 12M dominated by the
customer counts, see section 9). Optional: `*/10 8-18 * * 1-5 ... refresh_analytics_rollups --warm-only`
keeps the default views warm during office hours.

`ARIA_ANALYTICS_ROLLUPS=false` switches the tabs back to raw queries (e.g. while investigating a
mismatch).

## 5. Concurrency under stress

Automated tests with real threads and real transactions (TransactionTestCase):

| Scenario | Result |
|---|---|
| 50 parallel checkouts for a product with 5 units (`orders/tests/test_place_order.py`) | exactly 5 confirmed, 45 clean out-of-stock, stock 0, 5 SALE inventory movements, 5 captures; no charge for the 45 |
| 20 parallel duplicate refund requests, different idempotency keys, same items (`refunds/test_concurrency.py`) | 1 refund + 1 duplicate-refund flag recording 19 attempts (one unreviewed flag per order and matched refund) |
| 10 parallel approvals of the same refund version | 1 succeeds, 9 get the stale-version error |

In the load test itself, ~4 checkouts/s against products with stock never produced a double order, a
confirmed order without payment, or a negative stock level.

## 6. Load test results

### Baseline at peak, before vs after (140 users, 5 minutes, one 2-vCPU replica, 2 processes x 4 threads)

"Before" is the code at the start of this work (and `max_requests` 2000); "after" has every change in
this document. Latency in ms.

How the totals are counted: req/s is HTTP requests only (the sum of the endpoint rows). These runs
used a locustfile that also logged business outcomes (orders confirmed) as zero-time pseudo-requests,
~3.5 % of entries; they are excluded from req/s here, but Locust's aggregate percentiles still
included them, so the "All HTTP requests" p50 / p95 / p99 are really about the 48th / 95th / 99th
percentile of HTTP requests (slightly optimistic). Per-endpoint rows are exact. The locustfile now
counts outcomes outside the request stats.

| Endpoint | Before req/s | Before p50 / p95 / p99 (ms) | After req/s | After p50 / p95 / p99 (ms) | Errors after |
|---|---|---|---|---|---|
| `GET /` | 10.7 | 1400 / 1800 / 2000 | 15.2 | 210 / 470 / 570 | 0 |
| `GET /analytics/` | <0.1 | 230 / 2500 / 2500 | <0.1 | 370 / 640 / 640 | 0 |
| `GET /analytics/operations/` | <0.1 | 140 / 1900 / 1900 | <0.1 | 440 / 1300 / 1300 | 0 |
| `GET /analytics/pricing/` | <0.1 | 42 / 310 / 310 | <0.1 | 210 / 500 / 500 | 0 |
| `GET /analytics/products/` | <0.1 | 70 / 3100 / 3100 | <0.1 | 330 / 490 / 490 | 0 |
| `GET /analytics/refunds/` | <0.1 | 160 / 1800 / 1800 | <0.1 | 260 / 590 / 590 | 0 |
| `GET /analytics/sales/` | <0.1 | 150 / 3300 / 3300 | <0.1 | 210 / 690 / 690 | 0 |
| `GET /browse/?category=[id]` | 15.8 | 1500 / 1800 / 2100 | 22.1 | 240 / 490 / 600 | 0 |
| `GET /browse/?q=[text]` | 7.2 | 1400 / 1800 / 2100 | 10.2 | 230 / 490 / 610 | 0 |
| `POST /cart/add/[id]/` | 3.7 | 2600 / 3400 / 3600 | 3.9 | 290 / 590 / 700 | 0 |
| `GET /cart/checkout/ GET` | 3.7 | 1300 / 1800 / 2000 | 3.9 | 31 / 62 / 180 | 0 |
| `POST /cart/checkout/ place` | 3.6 | 2700 / 3400 / 3600 | 3.9 | 65 / 130 / 610 | 0 |
| `POST /cart/checkout/ review` | 3.7 | 1300 / 1700 / 1900 | 3.9 | 29 / 57 / 88 | 0 |
| `GET /console/` | 0.3 | 1500 / 1800 / 2500 | 0.3 | 200 / 470 / 580 | 0 |
| `GET /login/ GET` | 0.1 | 200 / 460 / 460 | 0.1 | 260 / 540 / 540 | 0 |
| `POST /login/ POST` | 0.1 | 290 / 530 / 530 | 0.1 | 280 / 350 / 350 | 0 |
| `GET /orders/` | 2.5 | 1400 / 1800 / 2100 | 3.1 | 230 / 480 / 590 | 0 |
| `GET /orders/[id]/` | 2.5 | 1400 / 1800 / 2000 | 3.1 | 260 / 500 / 590 | 0 |
| `GET /products/[id]/` | 25.5 | 1400 / 1700 / 2000 | 34.6 | 210 / 460 / 570 | 0 |
| `GET /staff/orders/?[filters]` | 0.8 | 1500 / 1900 / 2400 | 0.8 | 280 / 560 / 640 | 0 |
| `GET /staff/orders/[id]/` | 0.8 | 1500 / 1800 / 2000 | 0.8 | 240 / 510 / 620 | 0 |
| `GET /staff/refunds/?[filters]` | 1.3 | 1500 / 1800 / 2100 | 1.4 | 220 / 540 / 610 | 0 |
| `GET /staff/refunds/[id]/` | 1.3 | 1400 / 1800 / 2100 | 1.4 | 240 / 540 / 620 | 0 |
| All HTTP requests | 84.0 | 1400 / 2400 / 3200 | 108.9 | 190 / 480 / 600 | 0 |

| | Before | After |
|---|---|---|
| HTTP requests/s | 84.0 | 108.9 (all offered load served) |
| Checkouts confirmed/s | 3.64 | 3.87 (1,160 confirmed, 0 sold out) |
| Errors | 0 | 0 |
| App container CPU (of 200 %) | avg 109 %, max 201 % | avg 133 %, max 178 % |
| Postgres CPU (100 % = one core) | avg 25 %, max 58 % | avg 20 %, max 33 % |
| DB connections (max / active avg) | 10 / 0.3 | 9 / 0.2 |

Before, the replica was saturated: it could not keep up with the offered load (84 of ~109 req/s), so
every request queued (p50 1.4 s on pages that take ~30-70 ms alone). The database was nearly idle: the
app tier is the bottleneck.

### Tuning (140 users, 2 minutes each, same code)

| Container CPUs | Processes x threads | Other | HTTP req/s | p50 / p95 / p99 (ms) | App CPU avg |
|---|---|---|---|---|---|
| 2 | 2 x 4 | max_requests 2000 | 88.3 | 910 / 1,700 / 3,000 | 118 % |
| 2 | 4 x 2 | max_requests 2000 | 46.1 | 2,300 / 5,000 / 7,200 | 183 % |
| 2 | 4 x 4 | max_requests 2000 | 37.4 | 3,000 / 6,200 / 8,500 | 192 % |
| 2 | 2 x 4 | max_requests 20000, keepalive 5 | **102.1** | **180 / 440 / 620** | 138 % |
| 2 | 2 x 4 | max_requests 20000, keepalive 0 | 101.4 | 220 / 740 / 960 | 160 % |
| 4 | 2 x 4 | max_requests 2000 | 89.0 | 1,100 / 1,600 / 2,700 | 90 % |
| 4 | 4 x 4 | max_requests 2000 | 102.3 | 95 / 260 / 420 | 110 % |

What the numbers say:
- **More processes than CPUs hurts.** On 2 CPUs, 4 processes were twice as slow as 2: they compete for
  the same cores and each pays its own cache warm-up. Keep `WEB_CONCURRENCY` at about the container's
  vCPU count; threads (4) cover the I/O waits.
- **Worker recycling was the hidden cost.** `max_requests = 2000` restarted each process every 20-40 s
  at this load (a per-process CPU sample showed the busy worker being replaced mid-run). Each restart
  re-imports Django and starts with cold template and query caches. Raising it to 20,000 (still a
  restart every few minutes at peak, hours when quiet) was the single biggest win:
  p95 1.7 s -> 0.44 s, full load served. (Superseded by the 10-minute soak in the next section:
  recycling is now off by default.)
- **Keep-alive stays on (5 s).** Closing connections after every response spread work more evenly but
  cost more CPU per request and a worse tail. It is configurable (`GUNICORN_KEEPALIVE`) for platforms
  whose proxy holds few long-lived connections.
- **Twice the CPUs** with 4 processes gave p95 260 ms: the app tier scales with vCPUs, so scaling out
  replicas (or up to 4 vCPU) is the lever, not the database.
- `DB_CONN_MAX_AGE` 60 (unchanged): never more than 16 connections, almost all idle; persistent
  connections save a TLS handshake per request against Neon. Cache TTLs (analytics 10 min, workload 60 s,
  popular products 30 min) were not the limiting factor and stay.

### Step-up stress and soak (verification sweep, 2026-12-07)

Same method and one 2-vCPU replica (2 processes x 4 threads), code at the end of the hardening branch
(tasks 13-19), a fresh `aria_load` copy (120k orders), Ollama and the dev server stopped to free memory.
The app container was capped at 1.5 GB (it used 125-160 MB). Host free memory never went below 1.7 GB.

**Step-up stress** (`stepload.py`: start 70 users, +35 every 60 s, stop when the rolling p95 passes 2 s or a
step has > 1 % errors). Per step, at the end of the step:

| Users | HTTP req/s | p50 / p95 / p99 (ms) | Errors | App CPU (of 200 %) |
|---|---|---|---|---|
| 70 | 57 | 99 / 220 / 280 | 0 | ~75 % |
| 105 | 85 | 110 / 260 / 430 | 0 | ~100-130 % |
| 140 | 104 | 650 / 1,700 / 2,500 | 0 | ~200 % |
| 175 | 114 | 1,400 / 3,300 / 3,900 | 0 | ~180-200 % (stopped: p95 > 2 s) |

**Breaking point: ~110-115 HTTP req/s per 2-vCPU replica**, between 105 and 140 users (about 3-4
checkouts/s with this mix). The limit is app CPU (Postgres averaged 21 % of one core, at most 2 active
queries); past it, latency grows and nothing fails: 21,502 requests, 0 errors, 749 orders confirmed.
This is lower than the 145-165 req/s estimated earlier: the replica now spends ~1.6-1.9 % CPU per
req/s against ~1.2 % in the tuned baseline above, i.e. the pages added since (landing sections, header
category menus, session idle timeout, CSP nonces) may cost 25-50 % more CPU per request. That attribution
is an unprofiled hypothesis. The same table shows ~1.2-1.5 % CPU per req/s at low load (70-105 users: 57 req/s
at ~75 %, 85 req/s at ~100-130 %), close to the 1.2 % baseline; the extra cost appears only near
saturation, where thread contention and queueing also inflate CPU. Not profiled in this sweep; see section 9.

**Soak, 140 users for 10 minutes** (the expected peak), run twice:

| Run | Minutes 0-5 | Minutes 6-10 | Total |
|---|---|---|---|
| Worker recycling at 20,000 requests (the old default) | 114 req/s, p50 210-240 ms, p95 540-590 ms | **72-85 req/s, p50 1.3-1.8 s, p95 2.0-3.4 s**, app CPU fell to ~110 % | 57,941 requests, 0 errors, 2,256 orders confirmed |
| Recycling off (`GUNICORN_MAX_REQUESTS=0`, now the default) | 103-108 req/s, p50 0.8-0.9 s, p95 1.6-1.8 s | 105-114 req/s, p50 0.9-1.0 s, p95 1.8-2.2 s | 63,008 requests, 0 errors, 2,068 confirmed + 255 clean out-of-stock (no charge) |

What the soak found: with 2 x 4 at ~110 req/s each worker reached 20,000 requests after ~5.7 minutes
and was recycled. Locust's (and a proxy's) keep-alive connections from the recycled worker reconnected
to the worker that was still up and stayed there, so the replacement got almost no traffic: after the
run one worker had used 4 min 13 s of CPU and the other 18 s. One process (one core, one GIL) then
served nearly everything, throughput dropped by a third and latency tripled, and it did not recover.
With recycling off the second run held steady for the whole 10 minutes. Memory stayed flat in both
(app 139 -> 158 MB, Postgres 198 -> 240 MB), so there is no sign of a leak that recycling would need to
bound; every deploy or replica restart starts fresh workers. The default is now 0 (`gunicorn.conf.py`);
if recycling is ever needed, set `GUNICORN_KEEPALIVE=0` with it so connections spread again.

The second soak's latency (p95 ~2 s) is the replica sitting right at its knee: 140 users offer ~110
req/s, which is what one 2-vCPU replica can serve on this laptop. The first five minutes of the first
run (p95 0.55 s at the same load) show how close to the edge it is; background load on the shared laptop
moves it either way. Run-to-run noise on this machine is about +-10 % in throughput.

### Cloud stress test on Azure + Neon (2026-12-07)

The same locustfile, run in the cloud against **throwaway copies**. The live app and live database were
not touched.

- **App:** Azure Container Apps, Germany West Central (express environment), image `aria:1c08bf9`
  - production size: 0.5 vCPU / 1 GiB per replica, gunicorn 1 process x 4 threads
  - scaling 0-4 replicas
- **Database:** a separate Neon project (AWS eu-central-1, Postgres 18, Free plan) holding a copy of
  the scale-1 seed: 60k customers, 120k orders.
- **Load generator:** Locust 2.46, running inside Azure next to the app. It used `loadtest/locustfile.py`
  (with the HTTPS `Referer` fix) and a staged shape:
  - users: 35 / 140 / 280 / 420 / 35
  - stage lengths: 5 / 5 / 5 / 3 / 2 minutes
  - 140 users is the brief's peak: 1M transactions a month, about 4 checkouts/s plus browsing.

| Stage | Users | HTTP req/s | p50 / p95 / p99 | Errors |
|---|---:|---:|---|---:|
| Normal day (1/4 peak) | 35 | 31.8 | 50 / 100 / 150 ms | 0 |
| **Brief peak** | 140 | 113.9 | 120 / 250 / 300 ms | 0 |
| 2x peak | 280 | 221.7 | 480 ms / 1.3 s / 1.8 s | 0 |
| Spike, 3x peak | 420 | 216.1 | 1.3 / 3.9 / 5.3 s | 0 |
| Recovery | 35 | about 30 | back to normal within seconds | 0 |

**Totals and scaling.** The run made 150,717 requests in 20 minutes with 0 failures. Azure scaled the
app from 1 to 4 replicas (the set maximum) during the 2x stage.

**Ceiling: about 220 req/s on 4 x 0.5 vCPU.** At 3x peak, throughput stayed flat and requests queued:
pages got slower, but none failed. The limit is the app tier, not the database (pgbench below), so more
replicas or more CPU per replica raise it.

At the brief's peak the cloud p95 (250 ms) is well inside the target, unlike the laptop knee above.
The load is spread over replicas that Azure adds as traffic grows.

**Business rules held under load:**
- 5,639 orders were confirmed, each with exactly one captured payment.
- 286 checkouts hit out of stock; each authorization was voided, so there was no charge.
- No product's stock went below 0.

**pgbench** on the same Neon database, run from Azure at scale 20, 60 s per test:

| Test | Clients | TPS | Avg latency | Failed |
|---|---:|---:|---:|---:|
| TPC-B read/write, direct | 1 | 81 | 12.3 ms | 0 |
| TPC-B read/write, direct | 8 | 442 | 18.1 ms | 0 |
| TPC-B read/write, direct | 32 | 1,186 | 26.9 ms | 0 |
| TPC-B read/write, direct | 64 | 1,186 | 53.8 ms | 0 |
| Select-only, through the pooler | 64 | 8,392 | 7.6 ms | 0 |

Writes level off at about 1,190 TPS from 32 clients, against a peak need of about 4 checkouts/s.
Reads through the pooler reach about 8,400/s.

**Caveats:**
- **No scheduled jobs on this subscription.** The student subscription allows only express Container
  Apps environments: no Container Apps jobs, and no managed-identity pull from a registry. On this
  subscription, maintenance (migrate, cache table, rollups) runs at app startup instead of as
  scheduled jobs.
- **Neon usage counters lag.** The Free-plan counters showed 0 during the run, so a transfer or compute
  guard based on them could not be relied on. That is why the test used a separate throwaway project,
  not the live one.

**Raw results** are kept outside the repo, with the user:
- per-endpoint and per-second Locust CSVs;
- the Locust charts;
- `pgbench.log`;
- screen recordings of a shopper using the site during the normal and 2x stages.

## 7. Where the time goes

- **App CPU, mostly template rendering.** cProfile of a storefront page: ~39 ms of CPU under the profiler, most of it in the
  Django template engine (base template, navigation, ~50 `{% url %}` tags per page). Database time per
  storefront page is 1-3 ms. This is why the app container saturates long before Postgres.
- **Python threads share one core per process** (GIL): 4 threads in a process help with I/O waits (DB,
  cache) but not with rendering, so throughput per replica is ~50 req/s per vCPU on this mix.
- **Checkout is the heaviest write path** (row locks on the products in the cart, inventory movement,
  payment row, order confirmation, email) and stays at ~2-3x a page's latency, as expected.
- **Postgres** used about a quarter of one core at peak, with at most 2 active queries at a time.

## 8. Sizing for 1,000,000 transactions per month

From the measurements: one 2-vCPU replica breaks at ~110-115 req/s with the current code (step-up
stress, section 6), which is the expected peak, so peak needs two replicas each at ~50-60 % CPU; the
database needs well under one core for this traffic.

| Component | Recommendation | Why |
|---|---|---|
| App replicas | **2 x (2 vCPU, 4 GiB)**, autoscale on CPU/concurrent requests to 4 | 2 replicas carry peak at ~50-60 % CPU each (one alone is at its breaking point); autoscale out at ~60 % CPU; 4 covers ~2x peak. Keep the minimum at 2 so a deploy or a lost replica does not leave one replica at its limit. 4 GiB because each process holds the embedding model (~100-200 MB) |
| Gunicorn | `WEB_CONCURRENCY` = vCPUs (2), `GUNICORN_THREADS=4`, worker recycling off (`GUNICORN_MAX_REQUESTS=0`, default) | section 6 (soak) |
| Neon | Launch/Scale plan, **autoscaling 1-4 CU, scale-to-zero off**, pooled connection string for the app | ~0.25 core at peak here; 1 CU (~4 GB RAM) keeps the hot indexes in memory today. At 12M orders/year the database grows ~25 GB/year (100x the 257 MB seed incl. indexes) and analytics/staff search need more cache: plan for 2 CU baseline after the first year |
| Connections | ~8 per replica (2 x 4) through Neon's pooler; 4 replicas = 32 | far below pooler limits |
| Read replica | not needed yet | the database is not the bottleneck; consider one for analytics/CSV export once the operations/customers tabs (below) grow |
| Redis | not needed yet | `DatabaseCache` adds a few ms per request; move to Redis if cache reads show up in profiles or rate limits must be exact (docs/deploy.md) |
| Scheduled job | `refresh_analytics_rollups` daily | section 4 |

Rough cost at that size: 2 always-on 2-vCPU replicas on Azure Container Apps or two Render 2-CPU
instances plus Neon at 1-2 CU around the clock; check current pricing (docs/deploy.md section 7).

This sizing is for real traffic. A demo on a small Azure credit should scale to zero instead
(min 0, max 2 replicas at 0.5 vCPU / 1 GiB) and accept cold starts: docs/deploy.md section 8,
"Keeping Azure costs low", explains the trade-off.

## 9. What remains

- ~~**Operations tab** and **customer counts** read raw orders~~ **done (Task 15)**: both read the daily
  rollups (section 4); Operations no longer depends on order volume. The **customer counts** stay exact
  and read one rollup row per customer per day, so they still grow with buyers: about 2x faster than
  raw here, i.e. a few seconds cold for 12 months at 12M orders/year (estimate, not measured), inside
  the request timeout. If that is too slow, add a per-month customer table for whole months or switch to
  an approximate distinct count. `refresh_analytics_rollups` still warms every tab's default view, and
  `--warm-only` during office hours keeps them warm.
- **Very broad staff searches** (a term matching most rows, e.g. `example.test`) still take ~0.6 s at
  120k orders because the trigram index returns most of the table. Add a `statement_timeout` for the
  search queries and a minimum search length.
- **Redundant foreign-key indexes**: `order_items_product_id` and `orders_account_id` are covered by
  composite indexes; dropping them saves write time and space but needs a migration that removes Django's
  automatic FK index (`db_index=False`). Left for a later migration.
- **Overlapping refund risk indexes**: `idx_refunds_risk_sort` (all refunds) and the partial
  `idx_refunds_open_risk` (open ones) overlap. Both are tiny at 4.9k refunds (0.2 MB / 16 kB) and the
  partial one keeps the open-queue sort cheap as closed refunds pile up; revisit (keep one) if refund
  volume or write cost grows.
- **CPU per request near saturation looked ~25-50 % higher** than the tuned baseline in the 2026-12-07 stress run
  (section 6), but at low load it is ~1.2-1.5 % per req/s, near the baseline; the cause is an unprofiled hypothesis.
  Profile a storefront page and the home page again (cProfile, as in section 7) before the first big sale;
  the likely candidates are the landing sections, header category menus and per-request session writes.
- **Template rendering** is the main per-request cost: cached template fragments for navigation and
  category menus, or fewer `{% url %}` calls in the base template, would raise throughput per vCPU.
- **Partitioning** `orders` / `order_items` by month becomes worthwhile beyond a few years of data at
  this volume (retention: order status 7 years).

## 10. Laptop vs production: what these numbers do and don't say

- **Network latency is missing.** The app and Postgres were on the same Docker network (<0.1 ms per
  query). Neon in the same region adds ~1-3 ms per query, and pages run 5-20 queries: expect +20-60 ms
  per page and more for checkout, at the same CPU cost. Keep the app in the same region as Neon.
- **Neon is not this Postgres.** Its storage is remote (page reads on a cache miss are slower than a
  local NVMe), compute sizes are fixed RAM/CPU steps, and a scaled-to-zero database takes ~0.5 s to wake.
- **One machine ran everything.** Locust, Postgres and the app shared the laptop's CPUs and memory, and
  the laptop's hybrid cores are faster per thread than typical cloud vCPUs. A cloud vCPU may deliver
  noticeably less than the ~50 req/s per vCPU measured here. The cloud run in section 6 measured it:
  about 55 req/s per 0.5-vCPU replica at saturation (~220 req/s on 4 replicas), against a throwaway
  copy of the data. Re-measure with the same locustfile whenever the replica size or the code changes
  much.
- **The seed is one year at 10k orders/month.** Query plans at 12M rows were extrapolated, not
  measured; the rollups remove the parts that grow with orders, but plans can change at 100x the data.
- **External services were stubbed.** FakeGateway answers instantly; a real gateway adds 300-1,500 ms
  to checkout (threads wait on I/O, so more threads or async payment confirmation may be needed).
  Emails used the console backend. The chatbot (LLM calls) was not part of the load mix; its own limits
  are one open stream per account and per-account rate limits.

## 11. Ask Aria latency (policy answers)

Shoppers reported policy answers taking 15-30 s (one took ~72 s) on the local stack. Task 13
(2026-12-07) changed what reaches the model, not retrieval or the refusal gate: at most 3 sources,
each cut to ~700 characters; answers asked to be at most 3 short sentences; `ARIA_LLM_MAX_TOKENS`
1024 -> 350; Ollama gets `keep_alive: 30m` and `num_ctx: 2048`. The page also shows a typing
indicator at once and renders tokens as they stream (checked in the browser: the answer text grew in
11-14 steps before the stream ended).

Measured with a stdlib script that signs in as the E2E customer and calls `/api/chat/stream/` for 5
policy questions in a row (return window, snorkel refunds, shipping cost, warranty, wetsuit exchange).
Laptop CPU, Ollama `qwen3:4b-instruct` (Q4_K_M, no GPU), dev server, DB `aria_seed`. Time to first
token (TTFT) and total are wall clock per question; the means exclude nothing.

| Run | Mean TTFT | Mean total | Q2-Q5 TTFT | Q2-Q5 total | Mean words |
|---|---|---|---|---|---|
| Before (model cold for Q1) | 16.7 s | 26.4 s | 13.1 s | 23.1 s | 89 |
| After, model warm | 2.4 s | 6.0 s | 2.9 s | 6.9 s | 36 |
| After, model unloaded first (cold Q1: 39.0 s TTFT, model load) | 13.0 s | 17.1 s | 6.5 s | 11.0 s | 37 |

The two "after" runs differ mostly by the cold load and by other load on the laptop; on both, warm
questions finish in roughly half (or less) of the time they took before, and answers are ~60% shorter.
The first question after the model is unloaded still pays the load (~30-40 s on this CPU):
`keep_alive: 30m` keeps it loaded between questions, and `manage.py warm_models` can preload it.

Production does not use a laptop CPU model: chat answers come from the Claude API
(`claude-haiku-5-5`, `effort: low`, `max_tokens` 350, cached instructions block), a hosted model
that is expected to be much faster than a 4B model on a laptop CPU (not measured here: no API key in
this environment; use the live smoke test in rag/README.md), and embeddings come from fastembed
in-process. These local numbers are an upper bound for development,
not a production estimate.
